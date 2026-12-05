import sys
import os
import unittest

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services.topic_tracker import is_standalone_query, ConversationTopicTracker


class TestFollowUpQueries(unittest.TestCase):
    def setUp(self):
        self.followups = [
            "what about the fees?",
            "and duration?",
            "is it online?",
            "how much does it cost?",
            "what about placements?",
            "tell me more about that",
            "any discount for this program?",
            "can I do it part time?",
            "is there any EMI for that?",
            "what projects are included in it?",
            "how long is it?",
            "are classes live or recorded for this course?",
            "who teaches it?",
            "what are the timings for it?",
            "and what about eligibility?"
        ]

        self.standalone = [
            "What are the course fees and EMI options?",
            "Can you explain the curriculum modules for Data Analytics?",
            "What is the duration of the program?",
            "Where is your office located in Chennai?",
            "What core concepts of SQL are covered?"
        ]

    def test_15_followups_classified_as_non_standalone(self):
        print("\n" + "=" * 90)
        print(f"{'#':<3} | {'Follow-up Query':<48} | {'is_standalone':<15} | {'Result'}")
        print("=" * 90)
        for idx, q in enumerate(self.followups, 1):
            res = is_standalone_query(q)
            print(f"{idx:<3} | {q:<48} | {str(res):<15} | {'PASS (Follow-up)' if not res else 'FAIL (Expected False)'}")
            self.assertFalse(res, f"Query '{q}' should be classified as follow-up (is_standalone=False)")
        print("=" * 90)

    def test_standalone_queries_classified_as_standalone(self):
        print("\n" + "=" * 90)
        print(f"{'#':<3} | {'Standalone Query':<48} | {'is_standalone':<15} | {'Result'}")
        print("=" * 90)
        for idx, q in enumerate(self.standalone, 1):
            res = is_standalone_query(q)
            print(f"{idx:<3} | {q:<48} | {str(res):<15} | {'PASS (Standalone)' if res else 'FAIL (Expected True)'}")
            self.assertTrue(res, f"Query '{q}' should be classified as standalone (is_standalone=True)")
        print("=" * 90)

    def test_context_retention_across_followups(self):
        print("\n" + "=" * 90)
        print("CONTEXT RETENTION SIMULATION (Turn 1: 'Data Analytics' -> Turn 2: Follow-up)")
        print("=" * 90)
        
        for idx, q in enumerate(self.followups, 1):
            tracker = ConversationTopicTracker()
            # Turn 1: Lead asks about Data Analytics
            tracker.update_topic("I am interested in the Data Analytics program")
            self.assertEqual(tracker.active_program, "Data Analytics")

            # Turn 2: Follow-up query
            is_st = tracker.is_standalone(q)
            self.assertFalse(is_st)
            
            expanded = tracker.expand_query(q)
            # Topic context (Data Analytics) must be retained in expanded query
            has_context = "data analytics" in expanded.lower()
            print(f"{idx:<2} | Query: {q:<35} -> Expanded: {expanded}")
            self.assertTrue(has_context, f"Expanded query '{expanded}' lost active program context!")
        print("=" * 90)
        print("ALL 15 FOLLOW-UPS SUCCESSFULLY RETAINED CONVERSATION CONTEXT!\n")


if __name__ == "__main__":
    unittest.main()
