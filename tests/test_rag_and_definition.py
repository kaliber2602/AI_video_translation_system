"""
Automated Verification Suite for RAG and LLM Term/Definition Explanation
Tests that the LLM and Smart Context Reasoning engine synthesize genuine, natural
explanations from video transcript chunks without falling back to robotic template strings.
"""
import sys
import os
import unittest

# Add backend directory to sys.path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from app.services.llm_service import LLMService, SmartContextReasoningEngine

class TestRAGAndDefinition(unittest.TestCase):
    def setUp(self):
        self.llm_service = LLMService()
        self.sample_citations = [
            {
                "timestamp_formatted": "00:08",
                "start_time": 8.0,
                "end_time": 14.5,
                "text": "Chalk provides the essential friction between the smooth leather cue tip and the slick billiard ball.",
                "translated_text": "Lơ bida tạo ra độ ma sát thiết yếu giữa đầu cơ bida bằng da nhẵn và quả bóng bida trơn bóng.",
                "speaker": "Speaker 1",
            },
            {
                "timestamp_formatted": "00:22",
                "start_time": 22.0,
                "end_time": 28.0,
                "text": "Without chalk, the cue tip will slip off the ball surface during an angled stroke, causing a miscued shot.",
                "translated_text": "Nếu không có lơ, đầu cơ sẽ bị trượt khỏi bề mặt bóng khi đánh góc xiên, dẫn đến cú đánh hỏng.",
                "speaker": "Speaker 1",
            },
            {
                "timestamp_formatted": "00:45",
                "start_time": 45.0,
                "end_time": 52.0,
                "text": "Modern pool chalk contains silica and abrasive micro-particles rather than regular calcium carbonate blackboard chalk.",
                "translated_text": "Lơ bida hiện đại chứa silica và các hạt vi mài mòn chứ không phải là phấn canxi cacbonat viết bảng thông thường.",
                "speaker": "Speaker 1",
            }
        ]

    def test_why_how_question_synthesis(self):
        question = "Vì sao người chơi bida phải bôi lơ trước khi đánh?"
        reply = self.llm_service.generate_chat_answer(
            question=question,
            video_title="How Pool Chalk Works",
            citations=self.sample_citations,
        )
        self.assertIsNotNone(reply)
        self.assertGreater(len(reply), 50)
        # Verify NO robotic fallback phrases
        self.assertNotIn("Dựa trên nội dung video, tôi tìm thấy các đoạn liên quan", reply)
        self.assertNotIn("Trong đó, phân đoạn rõ ràng nhất nằm ở", reply)
        # Verify temporal citations exist
        self.assertTrue("[00:08]" in reply or "[00:22]" in reply or "[00:45]" in reply)
        print("\n[TEST PASS] Why/How Synthesis Response:")
        print(reply)

    def test_definition_explanation(self):
        term = "Chalk"
        result = self.llm_service.explain_definition_in_context(
            term=term,
            video_title="How Pool Chalk Works",
            citations=self.sample_citations,
            target_lang="vi",
        )
        self.assertIn("explanation", result)
        exp = result["explanation"]
        self.assertIsNotNone(exp)
        self.assertGreater(len(exp), 50)
        self.assertNotIn("Dựa trên nội dung video, tôi tìm thấy các đoạn liên quan", exp)
        print("\n[TEST PASS] Definition Explanation Response:")
        print(exp)

    def test_english_query_synthesis(self):
        question = "Why is friction important for cue sticks?"
        reply = self.llm_service.generate_chat_answer(
            question=question,
            video_title="How Pool Chalk Works",
            citations=self.sample_citations,
        )
        self.assertIsNotNone(reply)
        self.assertGreater(len(reply), 50)
        self.assertTrue("friction" in reply.lower() or "cue" in reply.lower())
        print("\n[TEST PASS] English Synthesis Response:")
        print(reply)

if __name__ == "__main__":
    unittest.main()
