import re
from typing import Dict, Any

class CareerRecommendationEngine:
    """
    Deterministic Career Recommendation Engine for Analytics Avenue.
    Maps candidate background, career goals, experience, and current salary
    to the best-fit learning path.
    """

    @classmethod
    def recommend(cls, background: str, goal: str = "", experience: str = "") -> Dict[str, Any]:
        bg_lower = background.lower()
        goal_lower = goal.lower()
        exp_lower = experience.lower()

        # Deterministic criteria checking
        is_tech_or_engineering = any(w in bg_lower for w in [
            "manufacturing", "mechanical", "civil", "electrical", "quality", "qa", 
            "testing", "tester", "sap", "consultant", "developer", "engineer", "software",
            "coding", "it", "cs", "computer", "programming", "sql"
        ])

        is_advanced_ai_goal = any(w in goal_lower for w in [
            "genai", "generative ai", "llm", "agent", "deep learning", "nlp", "vision", "ai"
        ])

        # Recommendation Logic
        if is_tech_or_engineering or is_advanced_ai_goal:
            # Recommend Data Engineering + GenAI Flagship program
            return {
                "course_name": "Data Engineering + Generative AI Program [Flagship]",
                "duration": "16 weeks",
                "prerequisites": "None (We teach Python & SQL from scratch, so no prior coding is needed).",
                "reasons": [
                    "Your background aligns perfectly with data pipeline architectures and process-oriented engineering.",
                    "Big data tools like Spark and Databricks are highly valued in industrial analytics and automation roles.",
                    "Generative AI skills (LLM orchestration) combined with Data Engineering will give you a significant edge in modern tech roles."
                ],
                "roadmap": [
                    "Weeks 1-4: SQL database querying & Python fundamentals.",
                    "Weeks 5-8: Core Data Engineering (ETL pipelines, Apache Spark, Databricks, Delta Lake).",
                    "Weeks 9-12: Cloud integration (AWS/Azure) & workflow orchestrators (Apache Airflow).",
                    "Weeks 13-16: Generative AI foundations, LLM agents, and Capstone projects."
                ],
                "expected_progression": "Transitions to Data Engineer, Analytics Engineer, or AI Automation Specialist (Salary range: ₹7–20 LPA depending on experience)."
            }
        else:
            # Recommend Data Analytics Program
            return {
                "course_name": "Data Analytics Program [Popular]",
                "duration": "3–4 months",
                "prerequisites": "None (Perfect for absolute beginners with zero programming experience).",
                "reasons": [
                    "Ideal for freshers and candidates transitioning from non-coding backgrounds (like commerce, science, arts, HR, or medical billing).",
                    "Focuses on highly in-demand business tools: SQL, Power BI, Tableau, and Python for data analysis.",
                    "Enables you to build data storytelling and dashboard creation skills valued in every industry."
                ],
                "roadmap": [
                    "Month 1: Advanced Excel & SQL Database fundamentals.",
                    "Month 2: Business Intelligence dashboards (Power BI & Tableau).",
                    "Month 3: Python for Data Analysis (Pandas, NumPy, Matplotlib) & basic statistics.",
                    "Month 4: Resume building, mock interviews, and project portfolio."
                ],
                "expected_progression": "Transitions to Data Analyst, BI Developer, Business Analyst, or SQL Developer (Salary range: ₹4.5–8 LPA)."
            }

    @classmethod
    def format_recommendation_response(cls, rec: Dict[str, Any], candidate_name: str = "there") -> str:
        reasons_str = "\n".join([f"• {r}" for r in rec["reasons"]])
        roadmap_str = "\n".join([f"  {step}" for step in rec["roadmap"]])
        
        response_text = f"""Hi {candidate_name}! Based on your background, here is my recommended learning path for you:

🎓 *Recommended Path:* {rec['course_name']}
⏳ *Duration:* {rec['duration']}
📋 *Prerequisites:* {rec['prerequisites']}

💡 *Why this is the best fit for you:*
{reasons_str}

📅 *Syllabus & Roadmap:*
{roadmap_str}

🚀 *Expected Career Progression:* {rec['expected_progression']}

Would you like to schedule a free one-on-one consultation with our Lead AI Scientist to discuss this roadmap in detail? 😊"""
        return response_text
