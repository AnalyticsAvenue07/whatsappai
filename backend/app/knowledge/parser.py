import os
import logging
import pypdf
import re
from typing import List, Dict, Any

logger = logging.getLogger(__name__)

class DocumentParser:
    """
    Parser to extract text and structure from PDFs according to their category.
    """

    @staticmethod
    def parse_pdf(file_path: str, category: str) -> List[Dict[str, Any]]:
        """
        Parses a PDF file and returns a list of parsed sections/items.
        Each item is a dictionary containing text and category-specific metadata.
        """
        if not os.path.exists(file_path):
            logger.error(f"File not found for parsing: {file_path}")
            return []
            
        try:
            if category == "organization":
                return DocumentParser._parse_organization(file_path)
            elif category == "faq":
                return DocumentParser._parse_faq(file_path)
            elif category == "email":
                return DocumentParser._parse_email(file_path)
            elif category == "whatsapp":
                return DocumentParser._parse_whatsapp(file_path)
            else:
                logger.error(f"Unsupported category: {category}")
                return []
        except Exception as e:
            logger.error(f"Failed to parse PDF {file_path} as {category}: {e}")
            return []

    @staticmethod
    def _parse_organization(file_path: str) -> List[Dict[str, Any]]:
        """
        Parses Organization PDFs (Brochure and Website Knowledge Base) into structured domain sections.
        """
        reader = pypdf.PdfReader(file_path)
        sections = []
        fn = os.path.basename(file_path).lower()
        is_brochure = "brochure" in fn
        source_authority = 70 if is_brochure else 80
        
        NOISE_PATTERNS = [
            r"client\s*&\s*student\s*testimonials",
            r"voices\s+that\s+reflect\s+our\s+work",
            r"testimonial\s+carousel",
            r"testimonials?",
            r"primary\s+navigation\s+menu",
            r"footer\s+navigation",
            r"external\s*/?\s*related\s+urls",
            r"contact\s+form\s+fields",
            r"newsletter\s+subscription",
            r"subscribe\s+to\s+our\s+newsletter",
            r"job\s+application\s+form\s+structure",
            r"career\s+journey\s+paths",
            r"students\s+and\s+new\s+grads",
            r"fill\s+the\s+application",
            r"returnship",
            r"confidentiality",
            r"accessibility",
            r"tagline:\s*[\"“']?smarter\s+teams",
            r"extraction\s+notes"
        ]

        if is_brochure:
            # Brochure page-by-page semantic parser
            for idx, page in enumerate(reader.pages):
                page_num = idx + 1
                text = page.extract_text() or ""
                lines = [l.strip() for l in text.split("\n") if l.strip()]
                if not lines:
                    continue
                    
                title = lines[0] if len(lines[0]) < 60 else f"Brochure Section P{page_num}"
                body = "\n".join(lines)
                body_lower = body.lower()
                
                if any(re.search(pat, body_lower) for pat in NOISE_PATTERNS):
                    continue
                    
                content_type = "company"
                program = "all"
                topic = "brochure_general"
                
                if any(w in body_lower for w in ["project", "capstone", "business project", "industrial projects"]):
                    content_type = "projects"
                    topic = "projects_portfolio"
                elif any(w in body_lower for w in ["curriculum", "module", "syllabus", "sql", "python", "power bi", "dax", "spark"]):
                    content_type = "curriculum"
                    topic = "course_curriculum"
                elif any(w in body_lower for w in ["fee", "emi", "payment", "scholarship", "cost"]):
                    content_type = "fees"
                    topic = "program_fees_emi"
                elif any(w in body_lower for w in ["placement", "career", "hiring", "interview preparation"]):
                    content_type = "placement"
                    topic = "placement_assistance"
                elif any(w in body_lower for w in ["mentor", "leadership", "founder", "about us", "overview"]):
                    content_type = "company"
                    topic = "company_mentorship"
                    
                if "data analytics" in body_lower or "power bi" in body_lower:
                    program = "data_analytics"
                elif "data engineering" in body_lower or "spark" in body_lower:
                    program = "data_engineering"
                elif "gen ai" in body_lower or "generative ai" in body_lower or "llm" in body_lower:
                    program = "generative_ai"
                elif "machine learning" in body_lower or "scikit" in body_lower:
                    program = "machine_learning"
                    
                sections.append({
                    "title": f"Brochure: {title} (P{page_num})",
                    "text": body,
                    "metadata": {
                        "type": "info",
                        "source_authority": source_authority,
                        "source_file": os.path.basename(file_path),
                        "page": page_num,
                        "content_type": content_type,
                        "program": program,
                        "topic": topic
                    }
                })
        else:
            # Website Knowledge Base section parser
            current_chapter = None
            current_heading = None
            current_subheading = None
            
            for page_idx, page in enumerate(reader.pages):
                page_num = page_idx + 1
                text = page.extract_text() or ""
                lines = text.split("\n")
                
                paragraph_text = []
                for line in lines:
                    line_stripped = line.strip()
                    if not line_stripped:
                        continue
                    
                    heading_match = re.match(r"^(\d+)\.\s+([^\n]+)", line_stripped)
                    subheading_match = re.match(r"^(\d+\.\d+)\s+([^\n]+)", line_stripped)
                    
                    if heading_match or subheading_match:
                        if paragraph_text:
                            sec_text = "\n".join(paragraph_text).strip()
                            sec_title = current_subheading or current_heading or "Introduction"
                            sec_lower = sec_text.lower()
                            
                            if not any(re.search(pat, sec_lower) for pat in NOISE_PATTERNS):
                                content_type = "company"
                                program = "all"
                                topic = sec_title.lower().replace(" ", "_")
                                
                                if "project" in sec_lower:
                                    content_type = "projects"
                                elif "curriculum" in sec_lower or "module" in sec_lower:
                                    content_type = "curriculum"
                                elif "fee" in sec_lower or "emi" in sec_lower:
                                    content_type = "fees"
                                elif "career" in sec_lower or "placement" in sec_lower:
                                    content_type = "placement"
                                    
                                if "data analytics" in sec_lower:
                                    program = "data_analytics"
                                elif "data engineering" in sec_lower:
                                    program = "data_engineering"
                                elif "gen ai" in sec_lower or "generative ai" in sec_lower:
                                    program = "generative_ai"
                                elif "machine learning" in sec_lower:
                                    program = "machine_learning"

                                sections.append({
                                    "title": sec_title,
                                    "text": sec_text,
                                    "metadata": {
                                        "type": "info",
                                        "source_authority": source_authority,
                                        "chapter": current_chapter,
                                        "heading": current_heading,
                                        "subheading": current_subheading,
                                        "page": page_num,
                                        "source_file": os.path.basename(file_path),
                                        "content_type": content_type,
                                        "program": program,
                                        "topic": topic
                                    }
                                })
                            paragraph_text = []
                        
                        if heading_match:
                            current_chapter = heading_match.group(1)
                            current_heading = heading_match.group(0).strip()
                            current_subheading = None
                        elif subheading_match:
                            current_subheading = subheading_match.group(0).strip()
                        paragraph_text.append(line_stripped)
                    else:
                        paragraph_text.append(line_stripped)
                        
                if paragraph_text:
                    sec_text = "\n".join(paragraph_text).strip()
                    sec_title = current_subheading or current_heading or "Introduction"
                    sec_lower = sec_text.lower()
                    if not any(re.search(pat, sec_lower) for pat in NOISE_PATTERNS):
                        sections.append({
                            "title": sec_title,
                            "text": sec_text,
                            "metadata": {
                                "type": "info",
                                "source_authority": source_authority,
                                "chapter": current_chapter,
                                "heading": current_heading,
                                "subheading": current_subheading,
                                "page": page_num,
                                "source_file": os.path.basename(file_path),
                                "content_type": "company",
                                "program": "all",
                                "topic": sec_title.lower().replace(" ", "_")
                            }
                        })
                        
        logger.info(f"DocumentParser._parse_organization extracted {len(sections)} sections from {os.path.basename(file_path)}.")
        return sections

    @staticmethod
    def _parse_faq(file_path: str) -> List[Dict[str, Any]]:
        """
        Parses FAQ PDFs (What's app QC.pdf, Whats app Chatbot Document.pdf, FAQ 2026.pdf) into clean Q&A chunks.
        """
        reader = pypdf.PdfReader(file_path)
        fn = os.path.basename(file_path).lower()
        full_text = "\n".join(p.extract_text() or "" for p in reader.pages)
        faqs = []

        if "qc" in fn:
            # Parse WhatsApp QC PDF
            pattern = re.compile(
                r"(\d+)\.\s*User\s*Question\s*(.*?)\s*Chatbot\s*Answer\s*Suggestion\s*(.*?)(?=\n\s*\d+\.\s*User\s*Question|\Z)",
                re.DOTALL | re.IGNORECASE
            )
            for match in pattern.finditer(re.sub(r"[ \t]+", " ", full_text)):
                q = match.group(2).strip()
                a = match.group(3).strip()
                a = re.sub(r"\n\s*\d+\.\s*User\s*Question.*", "", a, flags=re.DOTALL).strip()
                if q and a and len(a) > 5:
                    topic = "general"
                    q_lower = q.lower()
                    if "fee" in q_lower or "cost" in q_lower or "emi" in q_lower:
                        topic = "fees"
                    elif "gen ai" in q_lower or "generative ai" in q_lower:
                        topic = "generative_ai"
                    elif "curriculum" in q_lower or "module" in q_lower or "topic" in q_lower:
                        topic = "curriculum"
                    elif "duration" in q_lower or "month" in q_lower:
                        topic = "duration"
                    elif "banking" in q_lower or "bfsi" in q_lower or "manufacturing" in q_lower or "student" in q_lower:
                        topic = "career_transition"
                    faqs.append({
                        "title": f"QC FAQ: {q[:60]}",
                        "text": f"Topic / Inquiry: {q}\nGuidance: {a}",
                        "metadata": {
                            "type": "faq",
                            "source_authority": 50,
                            "topic": topic,
                            "content_type": "faq",
                            "source_file": os.path.basename(file_path),
                        }
                    })
        elif "chatbot document" in fn:
            # Parse WhatsApp Chatbot Document PDF
            pattern = re.compile(
                r"(\d+)\.\s*User\s*Question\s*(.*?)(?:Chatbot\s*Answer\s*(.*?))?(?:Suggestion\s*(.*?))(?=\n\s*\d+\.\s*User\s*Question|\Z)",
                re.DOTALL | re.IGNORECASE
            )
            for match in pattern.finditer(re.sub(r"[ \t]+", " ", full_text)):
                q = match.group(2).strip()
                cb_ans = (match.group(3) or "").strip()
                sugg = (match.group(4) or "").strip()
                a = sugg if (sugg and len(sugg) > 10) else cb_ans
                a = re.sub(r"https?://\S+", "", a).strip()
                a = re.sub(r"Observation:.*", "", a, flags=re.DOTALL).strip()
                if q and a and len(a) > 10:
                    topic = "general"
                    q_lower = q.lower()
                    if "manufacturing" in q_lower or "quality" in q_lower:
                        topic = "career_transition_manufacturing"
                    elif "supply chain" in q_lower:
                        topic = "career_transition_supply_chain"
                    elif "finance" in q_lower or "banking" in q_lower:
                        topic = "career_transition_finance"
                    elif "health" in q_lower or "medical" in q_lower:
                        topic = "career_transition_healthcare"
                    elif "test" in q_lower or "qa" in q_lower:
                        topic = "career_transition_testing"
                    elif "fee" in q_lower or "cost" in q_lower:
                        topic = "fees"
                    elif "salary" in q_lower or "hike" in q_lower or "package" in q_lower:
                        topic = "salary"
                    elif "curriculum" in q_lower or "learn" in q_lower or "ai-powered" in q_lower:
                        topic = "curriculum"
                    faqs.append({
                        "title": f"Chatbot Doc FAQ: {q[:60]}",
                        "text": f"Topic / Inquiry: {q}\nGuidance: {a}",
                        "metadata": {
                            "type": "faq",
                            "source_authority": 50,
                            "topic": topic,
                            "content_type": "faq",
                            "source_file": os.path.basename(file_path),
                        }
                    })
        elif "vs_major" in fn or "conversational faq" in fn:
            # Parse VS_Major FAQS for Automation (Conversational Q&A format)
            cleaned = re.sub(r"[ \t]+", " ", full_text)
            pattern = re.compile(
                r"(?:Q(\d+)[\.:]\s*)(.*?)(?:\s*A:\s*)(.*?)(?=(?:Q\d+[\.:]|\Z))",
                re.DOTALL | re.IGNORECASE
            )
            for match in pattern.finditer(cleaned):
                q_num = match.group(1) or ""
                q = " ".join(match.group(2).split())
                a = " ".join(match.group(3).split())
                if q and a and len(a) > 5:
                    topic = "general"
                    intent_path = "GENERAL.faq"
                    q_lower = q.lower()

                    if any(k in q_lower for k in ["what exactly does analytics avenue do", "what does analytics avenue do"]):
                        topic = "organization_overview"
                        intent_path = "ORGANIZATION.overview"
                    elif any(k in q_lower for k in ["training institute or an it company", "it company or a training institute", "training institute"]):
                        topic = "business_model"
                        intent_path = "ORGANIZATION.business_model"
                    elif any(k in q_lower for k in ["different from a regular edtech", "regular edtech"]):
                        topic = "differentiator"
                        intent_path = "ORGANIZATION.differentiator"
                    elif any(k in q_lower for k in ["learning philosophy"]):
                        topic = "learning_philosophy"
                        intent_path = "ORGANIZATION.philosophy"
                    elif any(k in q_lower for k in ["how is it actually used inside a company", "used inside a company", "how is data analytics actually used"]):
                        topic = "data_analytics_business_application"
                        intent_path = "EDUCATION.data_analytics_application"
                    elif any(k in q_lower for k in ["example of a practical problem", "practical problem i could actually work on"]):
                        topic = "practical_problem_examples"
                        intent_path = "PROJECT.practical_examples"
                    elif any(k in q_lower for k in ["fee", "cost", "emi", "payment", "scholarship", "pricing"]):
                        topic = "fees"
                        intent_path = "ENROLLMENT.fees"
                    elif any(k in q_lower for k in ["gen ai", "generative ai", "llm", "prompt", "rag", "langchain"]):
                        topic = "generative_ai"
                        intent_path = "EDUCATION.generative_ai"
                    elif any(k in q_lower for k in ["curriculum", "module", "syllabus", "python", "sql", "power bi", "spark"]):
                        topic = "curriculum"
                        intent_path = "COURSE.curriculum"
                    elif any(k in q_lower for k in ["placement", "job", "career", "interview", "salary", "hike", "referral"]):
                        topic = "career_placement"
                        intent_path = "CAREER.placement"
                    elif any(k in q_lower for k in ["mentor", "faculty", "trainer", "guidance"]):
                        topic = "mentorship"
                        intent_path = "COURSE.mentors"
                    elif any(k in q_lower for k in ["project", "capstone", "portfolio", "real-world"]):
                        topic = "projects"
                        intent_path = "PROJECT.list"
                    elif any(k in q_lower for k in ["duration", "month", "schedule", "timing", "batch", "weekend"]):
                        topic = "schedule_duration"
                        intent_path = "COURSE.duration"
                    elif any(k in q_lower for k in ["eligib", "degree", "non-it", "fresher", "background"]):
                        topic = "eligibility"
                        intent_path = "ENROLLMENT.eligibility"
                    elif any(k in q_lower for k in ["certificat"]):
                        topic = "certification"
                        intent_path = "COURSE.certification"

                    faqs.append({
                        "title": f"FAQ Q{q_num}: {q[:60]}",
                        "text": f"Topic / Inquiry: {q}\nGuidance: {a}",
                        "metadata": {
                            "type": "faq",
                            "faq_id": f"FAQ_VS_Q{q_num}" if q_num else "",
                            "source_authority": 95,
                            "topic": topic,
                            "intent_path": intent_path,
                            "content_type": "faq",
                            "source_file": os.path.basename(file_path),
                        }
                    })
        elif "major fqq" in fn or "major faq" in fn:
            # Parse Major FQQs for automation PDF (Numbered Questions with multi-point answers)
            cleaned = re.sub(r"[ \t]+", " ", full_text)
            pattern = re.compile(
                r"(?:^|\n)\s*(\d+)\.\s*([^?\n]+\?)\s*(.*?)(?=(?:^|\n)\s*\d+\.\s*[^?\n]+\?|\Z)",
                re.DOTALL
            )
            for match in pattern.finditer(cleaned):
                q = " ".join(match.group(2).split())
                a = " ".join(match.group(3).split())
                if q and a and len(a) > 5:
                    topic = "general"
                    q_lower = q.lower()
                    if any(k in q_lower for k in ["fee", "cost", "emi", "payment", "scholarship", "pricing"]):
                        topic = "fees"
                    elif any(k in q_lower for k in ["gen ai", "generative ai", "llm", "prompt", "rag", "langchain"]):
                        topic = "generative_ai"
                    elif any(k in q_lower for k in ["curriculum", "module", "syllabus", "python", "sql", "power bi", "spark", "tech"]):
                        topic = "curriculum"
                    elif any(k in q_lower for k in ["placement", "job", "career", "interview", "salary", "hike", "referral"]):
                        topic = "career_placement"
                    elif any(k in q_lower for k in ["mentor", "faculty", "trainer", "guidance"]):
                        topic = "mentorship"
                    elif any(k in q_lower for k in ["project", "capstone", "portfolio", "real-world"]):
                        topic = "projects"
                    elif any(k in q_lower for k in ["duration", "month", "schedule", "timing", "batch", "weekend"]):
                        topic = "schedule_duration"
                    elif any(k in q_lower for k in ["eligib", "degree", "non-it", "fresher", "background"]):
                        topic = "eligibility"
                    elif any(k in q_lower for k in ["certificat"]):
                        topic = "certification"

                    faqs.append({
                        "title": f"FAQ: {q[:60]}",
                        "text": f"Topic / Inquiry: {q}\nGuidance: {a}",
                        "metadata": {
                            "type": "faq",
                            "source_authority": 70,
                            "topic": topic,
                            "content_type": "faq",
                            "source_file": os.path.basename(file_path),
                        }
                    })
        else:
            # Parse FAQ 2026.pdf (Early Q&A + Multiline Tabular Rows)
            pages = [p.extract_text() or "" for p in reader.pages]
            for p_idx in range(min(3, len(pages))):
                text = pages[p_idx]
                lines = [l.strip() for l in text.split("\n") if l.strip()]
                i = 0
                while i < len(lines):
                    line = lines[i]
                    q_match = re.match(r"^(\d+)\.\s*([^\n]+)", line)
                    if q_match:
                        q_text = q_match.group(2).strip()
                        ans_lines = []
                        i += 1
                        while i < len(lines):
                            next_line = lines[i]
                            if re.match(r"^(\d+)\.\s*", next_line):
                                break
                            ans_lines.append(next_line)
                            i += 1
                        ans_text = " ".join(ans_lines).strip()
                        if not ans_text and "?" in q_text:
                            parts = q_text.split("?", 1)
                            q_text = parts[0].strip() + "?"
                            ans_text = parts[1].strip()
                        if q_text and ans_text and len(ans_text) > 10:
                            topic = "general"
                            q_lower = q_text.lower()
                            if "curriculum" in q_lower or "update" in q_lower:
                                topic = "curriculum"
                            elif "doubt" in q_lower or "mentor" in q_lower:
                                topic = "mentorship"
                            elif "fee" in q_lower or "cost" in q_lower:
                                topic = "fees"
                            elif "working" in q_lower or "schedule" in q_lower:
                                topic = "schedule"
                            faqs.append({
                                "title": f"FAQ 2026: {q_text[:60]}",
                                "text": f"Topic / Inquiry: {q_text}\nGuidance: {ans_text}",
                                "metadata": {
                                    "type": "faq",
                                    "source_authority": 50,
                                    "topic": topic,
                                    "content_type": "faq",
                                    "source_file": os.path.basename(file_path),
                                }
                            })
                        continue
                    i += 1

            # Tabular parser for remaining pages
            tabular_text = "\n".join(pages[3:])
            tabular_lines = [l.strip() for l in tabular_text.split("\n") if l.strip()]
            current_row = None
            rows = []
            date_emp_pattern = re.compile(
                r"^(\d{2}/\d{2}/\d{4})\s*([A-Za-z]+)\s*(Career growth|Job switch|Salary Hike|General|Placement Preperation|Placement Preparation|Intern|Fee negotiation|Courses)?\s*(.*)",
                re.IGNORECASE
            )
            for line in tabular_lines:
                m = date_emp_pattern.match(line)
                if m:
                    if current_row:
                        rows.append(current_row)
                    current_row = {
                        "date": m.group(1),
                        "emp": m.group(2),
                        "category": (m.group(3) or "General").strip(),
                        "text": m.group(4).strip()
                    }
                else:
                    if current_row:
                        current_row["text"] += " " + line
            if current_row:
                rows.append(current_row)

            for r in rows:
                raw = r["text"]
                q = ""
                a = ""
                if "?" in raw:
                    parts = raw.split("?", 1)
                    q = parts[0].strip() + "?"
                    a = parts[1].strip()
                elif "Answer:" in raw or "Solution:" in raw:
                    parts = re.split(r"(?:Answer:|Solution:)", raw, maxsplit=1)
                    q = parts[0].strip()
                    a = parts[1].strip() if len(parts) > 1 else ""
                
                # Reject invalid/empty answers or corrupted statements
                if q and a and len(a) > 15:
                    if "not looking for" in q.lower() and len(a) < 20:
                        continue
                    faqs.append({
                        "title": f"FAQ Tabular: {q[:60]}",
                        "text": f"Question: {q}\nAnswer: {a}",
                        "metadata": {
                            "type": "faq",
                            "source_authority": 50,
                            "topic": r["category"].lower().replace(" ", "_"),
                            "content_type": "faq",
                            "source_file": os.path.basename(file_path),
                        }
                    })

        # Deduplicate FAQs
        seen = set()
        dedup_faqs = []
        for faq in faqs:
            key = faq["text"].lower()
            if key not in seen:
                seen.add(key)
                dedup_faqs.append(faq)
                
        logger.info(f"DocumentParser._parse_faq extracted {len(dedup_faqs)} clean FAQs from {os.path.basename(file_path)}.")
        return dedup_faqs

    @staticmethod
    def _parse_email(file_path: str) -> List[Dict[str, Any]]:
        """
        Parses the Email Templates PDF, page-by-page.
        """
        reader = pypdf.PdfReader(file_path)
        templates = []
        
        for page_idx, page in enumerate(reader.pages):
            page_num = page_idx + 1
            text = page.extract_text() or ""
            text = text.strip()
            if not text:
                continue
                
            lines = [l.strip() for l in text.split("\n") if l.strip()]
            if not lines:
                continue
                
            title = lines[0]
            if len(lines) > 1 and len(title) < 15:
                title += " | " + lines[1]
                
            topic = "general_email"
            if "awareness" in text.lower():
                topic = "awareness_email"
            elif "consideration" in text.lower():
                topic = "consideration_email"
            elif "discussion" in text.lower():
                topic = "discussion_email"
            elif "purchase" in text.lower():
                topic = "purchase_email"
            elif "onboarding" in text.lower():
                topic = "onboarding_email"
            elif "prescription" in text.lower():
                topic = "prescription_email"
            elif "499" in text.lower():
                topic = "form_499_email"
            elif "not interested" in text.lower() or "closing" in text.lower():
                topic = "closing_email"

            templates.append({
                "title": title,
                "text": text,
                "metadata": {
                    "type": "template",
                    "topic": topic,
                    "page": page_num
                }
            })
            
        logger.info(f"Email parser extracted {len(templates)} email template pages.")
        return templates

    @staticmethod
    def _parse_whatsapp(file_path: str) -> List[Dict[str, Any]]:
        """
        Parses the WhatsApp Templates PDF, page-by-page.
        """
        reader = pypdf.PdfReader(file_path)
        templates = []
        
        for page_idx, page in enumerate(reader.pages):
            page_num = page_idx + 1
            text = page.extract_text() or ""
            text = text.strip()
            if not text:
                continue
                
            lines = [l.strip() for l in text.split("\n") if l.strip()]
            if not lines:
                continue
                
            title = lines[0]
            
            topic = "general_whatsapp"
            if "automobile" in text.lower():
                topic = "automobile_whatsapp"
            elif "commerce" in text.lower():
                topic = "ecommerce_whatsapp"
            elif "supplychain" in text.lower() or "supply chain" in text.lower():
                topic = "supplychain_whatsapp"
            elif "health care" in text.lower() or "healthcare" in text.lower():
                topic = "healthcare_whatsapp"
            elif "transition" in text.lower() or "unemployee" in text.lower():
                topic = "career_transition_whatsapp"
            elif "student" in text.lower():
                if "internship" in text.lower():
                    topic = "internship_students_whatsapp"
                else:
                    topic = "students_whatsapp"
                    
            intent = "awareness"
            if "consideration" in text.lower() or "cs" in lines or "con s" in lines:
                intent = "consideration"
            elif "decision" in text.lower() or "ds" in lines or "des s" in lines:
                intent = "decision"
            elif "purchase" in text.lower() or "ps" in lines or "pur s" in lines:
                intent = "purchase"

            templates.append({
                "title": title,
                "text": text,
                "metadata": {
                    "type": "template",
                    "topic": topic,
                    "intent": intent,
                    "page": page_num
                }
            })
            
        logger.info(f"WhatsApp parser extracted {len(templates)} whatsapp template pages.")
        return templates

