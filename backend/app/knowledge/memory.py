import logging
from typing import List, Dict, Any, Optional
from groq import Groq
from app.config import settings

logger = logging.getLogger(__name__)

class ConversationMemory:
    """
    Manages conversational memory including topics, summaries, preferences,
    and recent exchanges to keep token usage low.
    """
    def __init__(self) -> None:
        pass

    def update_memory(
        self,
        history: List[Dict[str, str]],
        existing_summary: str = "",
        existing_topic: str = "",
        existing_preferences: str = ""
    ) -> Dict[str, str]:
        """
        Updates the summary, topic, and preferences from the latest exchanges using LLM.
        """
        updates = {
            "summary": existing_summary,
            "topic": existing_topic,
            "preferences": existing_preferences
        }
        
        if not history:
            return updates

        latest_exchanges = ""
        for turn in history[-4:]:
            latest_exchanges += f"{turn['role']}: {turn['content']}\n"

        prompt = f"""Review the conversation history and existing context state, and output updated state fields.

Existing State:
Summary: {existing_summary}
Current Topic: {existing_topic}
Preferences: {existing_preferences}

New messages:
{latest_exchanges}

Analyze the new messages and provide the updated fields.
Format your output exactly as:
Summary: <1-2 sentence rolling summary of the chat>
Topic: <current subject: e.g., fees, placements, data_engineering, None>
Preferences: <user details like name, career background, preferences, or None>"""

        try:
            from app.services.ai_service import call_gpt_oss_sync
            completion = call_gpt_oss_sync(
                messages=[{"role": "user", "content": prompt}],
                temperature=0.0,
                max_tokens=200,
                reasoning_effort="low"
            )
            response = completion.choices[0].message.content.strip()
            
            # Parse fields
            for line in response.split("\n"):
                if line.lower().startswith("summary:"):
                    updates["summary"] = line.split(":", 1)[1].strip()
                elif line.lower().startswith("topic:"):
                    updates["topic"] = line.split(":", 1)[1].strip()
                elif line.lower().startswith("preferences:"):
                    updates["preferences"] = line.split(":", 1)[1].strip()
                    
            logger.info(f"Updated memory state: {updates}")
        except Exception as e:
            logger.error(f"Error updating conversation memory summary: {e}")
            # Fallback: simple copy
            if not existing_summary and len(history) > 0:
                updates["summary"] = f"User is asking about {history[0]['content'][:60]}..."
                
        return updates

    def get_formatted_context(self, summary: str, topic: str, preferences: str) -> str:
        """Returns structured memory text for prompt injection."""
        parts = []
        if summary and summary.lower() != "none":
            parts.append(f"- Summary of discussion: {summary}")
        if topic and topic.lower() != "none":
            parts.append(f"- Current topic of interest: {topic}")
        if preferences and preferences.lower() != "none":
            parts.append(f"- User details / preferences: {preferences}")
            
        if parts:
            return "CONVERSATION STATE & SUMMARY:\n" + "\n".join(parts)
        return ""
