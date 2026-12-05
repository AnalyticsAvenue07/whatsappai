import os
import logging
import pypdf
import re

logger = logging.getLogger(__name__)

class DocumentClassifier:
    """
    Classifier to automatically identify the collection category of a PDF document
    based on its text content.
    """

    @staticmethod
    def classify_pdf(file_path: str) -> str:
        """
        Classifies a PDF file into one of: 'organization', 'faq', 'email', 'whatsapp', or 'unknown'.
        """
        if not os.path.exists(file_path):
            logger.error(f"File not found for classification: {file_path}")
            return "unknown"
            
        try:
            reader = pypdf.PdfReader(file_path)
            # Safe parsing check
            if len(reader.pages) == 0:
                logger.warning(f"Empty PDF or corrupted: {file_path}")
                return "unknown"
                
            # Sample text from first few pages (up to 10 pages for robust signature detection)
            sample_text = ""
            for i in range(min(10, len(reader.pages))):
                txt = reader.pages[i].extract_text()
                if txt:
                    sample_text += txt + "\n"
                    
            # Normalize text by collapsing multiple spaces and newlines into a single space
            sample_text_clean = " ".join(sample_text.lower().split())
            
            # 1. Organization Details Check
            org_signatures = [
                "complete organizational knowledge base",
                "analytics avenue complete organizational",
                "website content extract",
                "tagline (site meta description): ai business partner"
            ]
            if any(sig in sample_text_clean for sig in org_signatures):
                return "organization"
                
            # 2. FAQ Check
            faq_signatures = [
                "question solution",
                "have there been any updates to the curriculum?",
                "is it offline or online",
                "madhu question solution",
                "priya question solution"
            ]
            faq_hits = sum(1 for sig in faq_signatures if sig in sample_text_clean)
            if faq_hits >= 1 or ("question" in sample_text_clean and "solution" in sample_text_clean):
                return "faq"
                
            # 3. Email Template Check
            email_signatures = [
                "call not picked",
                "follow up 1",
                "follow up 3",
                "dear name",
                "discussion stage",
                "onboarding session recording",
                "499 form fill out",
                "mail templates"
            ]
            email_hits = sum(1 for sig in email_signatures if sig in sample_text_clean)
            if email_hits >= 2 or "mail templates" in sample_text_clean:
                return "email"
                
            # 4. Whatsapp Template Check
            whatsapp_signatures = [
                "automobile industry aw",
                "e-commerce aw",
                "supplychain aw",
                "health care aw",
                "awareness stage",
                "consideration stage",
                "decision stage",
                "purchase stage",
                "whatsapp document"
            ]
            whatsapp_hits = sum(1 for sig in whatsapp_signatures if sig in sample_text_clean)
            if whatsapp_hits >= 2 or "whatsapp document" in sample_text_clean:
                return "whatsapp"

        except Exception as e:
            logger.error(f"Error classifying PDF {file_path}: {e}")
            return "unknown"
            
        return "unknown"
