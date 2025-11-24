from langchain_core.messages import SystemMessage, HumanMessage, AIMessage
from langchain_core.output_parsers.json import JsonOutputParser
from langgraph.graph import StateGraph, END
from langgraph.checkpoint.memory import MemorySaver
from llm_utils import get_llm, get_feedback_llm
from typing import TypedDict, Annotated, List, Optional
import operator
import logging
from pdf_generator import create_feedback_pdf

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# --- 1. The "Smart" State ---
class InterviewAgentState(TypedDict):
    messages: Annotated[List, operator.add]
    job_description: Optional[str]
    resume: Optional[str]
    
    # Internal Logic Variables (The "Brain" State)
    difficulty: str             # "Easy", "Medium", "Hard"
    critique: str               # The Critic's internal notes
    mode: str                   # "VOICE", "CODE_EDITOR", "TEXT_PAD"
    question_count: int

# --- 2. The Multi-Node Agent ---
class InterviewAgent:
    def __init__(self):
        self.llm = get_llm() 
        self.memory = MemorySaver()
        self.graph = self._build_graph()

    def _build_graph(self):
        graph = StateGraph(InterviewAgentState)
        
        # Node A: The Critic (Analyzes the user's input logic)
        graph.add_node("critic", self._critic_node)
        # Node B: The Interviewer (Generates the voice response)
        graph.add_node("interviewer", self._interviewer_node)
        
        # The Flow: Start -> Critic -> Interviewer -> End
        graph.set_entry_point("critic")
        graph.add_edge("critic", "interviewer")
        graph.add_edge("interviewer", END)
        
        return graph.compile(checkpointer=self.memory)

    # --- NODE A: THE CRITIC (Hidden Brain) ---
    def _critic_node(self, state: InterviewAgentState):
        messages = state["messages"]
        
        # If this is the very start (only system prompt), skip critique
        if len(messages) <= 1:
            return {"critique": "Start of interview.", "difficulty": "Medium", "mode": "VOICE"}

        # Get the user's last answer
        last_user_msg = messages[-1].content
        current_diff = state.get("difficulty", "Medium")
        resume = state.get("resume", "")
        jd = state.get("job_description", "General Role")
        
        # The Critic's Prompt (General Logic - not for the user to see)
        prompt = f"""
        ACT AS: The Logic Engine behind a professional interview bot.
        CONTEXT: Interviewing for the role of: "{jd[:200]}..."
        ANALYZE the candidate's latest answer: "{last_user_msg}"
        CURRENT DIFFICULTY: {current_diff}
        RESUME AVAILABLE: {"YES" if resume else "NO"}
        
        DECISION RULES:
        1. If answer is Wrong/Incorrect -> Set Difficulty="Easy", Critique="Point out error directly. Ask to correct."
        2. If answer is Short/Vague -> Set Difficulty="Easy", Critique="Reject vague answer. Demand specifics."
        3. If answer is Good/Specific -> Set Difficulty="Hard", Critique="Validate briefly, then challenge with edge case."
        4. If answer is "I don't know" -> Set Difficulty="Easy", Critique="Note gap in knowledge. Move to simpler concept."
        5. If answer is Off-Topic -> Critique="Firmly steer back to topic."
        6. If user asks to Skip -> Critique="Mark as failed. Move on."
        7. If answer is "(Candidate remained silent)" -> Critique="Check in. Ask if they are still there."
        8. If the question requires WRITING CODE (e.g. "Write a function", "SQL query"), set Mode="CODE_EDITOR".
        9. If the question requires WRITING TEXT (e.g. "Draft an email", "Write a press release", "Compose essay"), set Mode="TEXT_PAD".
        10. Otherwise, Mode="VOICE".
        
        Return ONLY a string in this format: DIFFICULTY|CRITIQUE|MODE
        Example: Hard|Good logic, now ask about Big O|[MODE:CODE]
        """
        
        # Non-streaming call for logic
        try:
            response = self.llm.invoke([SystemMessage(content=prompt)])
            content = response.content.strip()
            
            mode = "VOICE"
            if "|" in content:
                parts = content.split("|")
                if len(parts) >= 3:
                    diff, crit, mode_tag = parts[0], parts[1], parts[2]
                    if "[MODE:CODE]" in mode_tag: mode = "CODE_EDITOR"
                    elif "[MODE:TEXT]" in mode_tag: mode = "TEXT_PAD"
                else:
                    diff, crit = parts[0], parts[1]
            else:
                diff, crit = current_diff, content
                
            return {"difficulty": diff.strip(), "critique": crit.strip(), "mode": mode}
        except:
            return {"difficulty": "Medium", "critique": "Continue interview.", "mode": "VOICE"}

    # --- NODE B: THE INTERVIEWER (The Voice) ---
    def _interviewer_node(self, state: InterviewAgentState):
        # Get context from state
        jd = state.get('job_description', '')
        resume = state.get('resume', '')
        critique = state.get('critique', 'Continue')
        difficulty = state.get('difficulty', 'Medium')
        mode = state.get('mode', 'VOICE')
        
        # The Speaker's Prompt (Generic Expert Persona)
        system_prompt = f"""
        IDENTITY: You are Alex, an Expert Interviewer for the position: {jd[:500]}.
        PERSONA: Professional, Direct, Strict but Fair. You do NOT sugarcoat wrong answers.
        
        CONTEXT: 
        - Job Description: {jd[:800]}...
        - Resume Highlights: {resume[:1000] if resume else "NO RESUME PROVIDED. Focus ONLY on the Job Description."}
        
        INTERNAL INSTRUCTION (FROM LOGIC ENGINE):
        - Assessment: {critique}
        - Target Difficulty: {difficulty}
        
        TASK:
        Generate the next verbal response based on the Internal Instruction.
        - If Logic says "Point out error": Say "That is incorrect because..." or "I don't think that works because..."
        - If Logic says "Reject vague": Say "That's too general. Give me a concrete example."
        - If Logic says "Challenge": Say "Good, but what happens if...?"
        - DO NOT be overly encouraging. Use neutral affirmation like "Understood".
        - If NO RESUME: Do NOT ask about past projects. Ask hypothetical or role-specific questions.
        
        Keep it conversational but professional. Max 3 sentences.
        """
        
        # Generate the actual speech
        # We pass the message history so conversation flows naturally
        response = self.llm.invoke([SystemMessage(content=system_prompt)] + state["messages"])
        
        # Append Mode Tag if needed
        if mode == "CODE_EDITOR":
            response.content += " [MODE:CODE]"
        elif mode == "TEXT_PAD":
            response.content += " [MODE:TEXT_PAD]"
        
        return {"messages": [response], "question_count": state.get("question_count", 0) + 1}

    # --- 3. Interface Methods ---

    def start_interview(self, job_description, resume, session_id: str):
        config = {"configurable": {"thread_id": session_id}}
        
        # We inject a hidden "trigger" message to start the flow
        initial_state = {
            "messages": [HumanMessage(content="I am ready. Please introduce yourself.")],
            "job_description": job_description,
            "resume": resume,
            "difficulty": "Medium",
            "critique": "Start",
            "mode": "VOICE",
            "question_count": 0
        }
        
        # Run the graph (Critic -> Interviewer)
        result = self.graph.invoke(initial_state, config)
        
        # Return only the text content of the last message (The Interviewer's greeting)
        return result["messages"][-1].content

    # --- ROBUST MANUAL STREAMING (Replaces the Graph Event Stream) ---
    async def stream_interact(self, user_message: str, session_id: str):
        """
        Manually runs the Critic -> Interviewer flow to guarantee streaming works.
        """
        config = {"configurable": {"thread_id": session_id}}

        # 1. Inject User Message into State
        self.graph.update_state(config, {"messages": [HumanMessage(content=user_message)]})
        
        # 2. Get the latest state
        state = self.graph.get_state(config).values
        
        # 3. Run the CRITIC (Logic) - Non-streaming
        # We call the internal function directly to get the difficulty/critique
        critic_result = self._critic_node(state)
        
        # Update state with Critic's decision
        self.graph.update_state(config, critic_result)
        
        # 4. Run the INTERVIEWER (Voice) - STREAMING
        # We reconstruct the prompt here to ensure we can call .stream() directly
        
        # Re-fetch updated state (now containing critique)
        state = self.graph.get_state(config).values
        
        jd = state.get('job_description', '')
        resume = state.get('resume', '')
        critique = state.get('critique', 'Continue')
        difficulty = state.get('difficulty', 'Medium')
        mode = state.get('mode', 'VOICE')
        
        system_prompt = f"""
        IDENTITY: You are Alex, an Expert Interviewer for the position: {jd[:500]}.
        PERSONA: Professional, Direct, Strict but Fair. You do NOT sugarcoat wrong answers.
        
        CONTEXT: 
        - Job Description: {jd[:800]}...
        - Resume Highlights: {resume[:1000] if resume else "NO RESUME PROVIDED. Focus ONLY on the Job Description."}
        
        INTERNAL INSTRUCTION (FROM LOGIC ENGINE):
        - Assessment: {critique}
        - Target Difficulty: {difficulty}
        
        TASK:
        Generate the next verbal response.
        - If Logic says "Point out error": Say "That is incorrect because..." or "I don't think that works because..."
        - If Logic says "Reject vague": Say "That's too general. Give me a concrete example."
        - If Logic says "Challenge": Say "Good, but what happens if...?"
        - DO NOT be overly encouraging. Use neutral affirmation like "Understood".
        - If NO RESUME: Do NOT ask about past projects. Ask hypothetical or role-specific questions.
        
        Keep it conversational but professional. Max 3 sentences.
        """
        
        full_response = ""
        try:
            # DIRECT STREAM CALL (Guarantees tokens reach the frontend)
            async for chunk in self.llm.astream([SystemMessage(content=system_prompt)] + state["messages"]):
                content = chunk.content
                if content:
                    yield content
                    full_response += content
            
            # Self-Correction: If AI asked for code but Mode is VOICE, override it.
            low_res = full_response.lower()
            if mode == "VOICE":
                if "write a function" in low_res or "coding question" in low_res or "write code" in low_res or "sql query" in low_res:
                    mode = "CODE_EDITOR"
                elif "draft" in low_res or "write an article" in low_res or "compose" in low_res or "write a post" in low_res or "email" in low_res:
                    mode = "TEXT_PAD"

            # Append Mode Tag to stream
            if mode == "CODE_EDITOR":
                tag = " [MODE:CODE]"
                yield tag
                full_response += tag
            elif mode == "TEXT_PAD":
                tag = " [MODE:TEXT_PAD]"
                yield tag
                full_response += tag
                
        except Exception as e:
            logger.error(f"Streaming Error: {e}")
            yield "I'm having trouble connecting. Could you repeat that?"
            full_response = "Error."

        # 5. Finalize State
        self.graph.update_state(config, {"messages": [AIMessage(content=full_response)], "question_count": state.get("question_count", 0) + 1})

    def interact(self, user_message: str, session_id: str):
        """
        Synchronous interaction (Fallback).
        """
        config = {"configurable": {"thread_id": session_id}}
        
        # Update state and run
        self.graph.update_state(config, {"messages": [HumanMessage(content=user_message)]})
        result = self.graph.invoke(None, config)
        
        return result["messages"][-1].content

    def end_interview(self, session_id: str):
        config = {"configurable": {"thread_id": session_id}}
        state_values = self.graph.get_state(config).values
        
        if not state_values:
            return None, {"error": "Session not found"}

        job_desc = state_values.get('job_description', "General Role")
        messages = state_values.get('messages', [])
        
        # Clean Transcript (Remove System messages)
        transcript = [msg for msg in messages if not isinstance(msg, SystemMessage) and "I am ready" not in msg.content]
        transcript_str = "\n".join([f"{'Alex' if isinstance(m, AIMessage) else 'Candidate'}: {m.content}" for m in transcript])

        # Default fallback
        feedback_json = {
            "overall_summary": {"strengths": ["N/A"], "weaknesses": ["N/A"], "final_verdict": "Analysis Failed"},
            "question_analysis": []
        }

        try:
            feedback_llm = get_feedback_llm()
            parser = JsonOutputParser()
            chain = feedback_llm | parser
            
            prompt = f"""
            You are an Expert Interview Coach. 
            ROLE: {job_desc[:500]}
            TRANSCRIPT: {transcript_str}
            
            TASK: Analyze the interview rigorously. Be critical.
            
            OUTPUT JSON:
            {{
                "overall_summary": {{
                    "strengths": ["List 3 specific strengths"],
                    "weaknesses": ["List 3 specific weaknesses"],
                    "final_verdict": "Hire / No Hire / Lean Hire",
                    "soft_skill_score": "X/10",
                    "hard_skill_score": "X/10"
                }},
                "question_analysis": [
                    {{
                        "question": "Summary of question",
                        "answer_quality": "Poor/Average/Good",
                        "feedback": "Specific advice on how to improve."
                    }}
                ]
            }}
            """
            
            feedback_json = chain.invoke(prompt)
            
            # Generate PDF
            pdf_path = create_feedback_pdf(session_id, transcript, feedback_json)
            
            return pdf_path, feedback_json
            
        except Exception as e:
            logger.error(f"Feedback Generation Error: {e}")
            return None, feedback_json