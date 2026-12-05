"""
Meta WhatsApp API Template Sync & Verification Script
Registers and checks the status of all CRM pipeline WhatsApp message templates with Meta WhatsApp Cloud API (WABA).
"""

import os
import sys
import json
import time
import urllib.request
import urllib.error

# Ensure UTF-8 output on Windows terminal
if sys.stdout.encoding != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

def load_env(path: str) -> dict:
    env_vars = {}
    if not os.path.exists(path):
        return env_vars
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env_vars[k.strip()] = v.strip()
    return env_vars

ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
env = load_env(ENV_PATH)
TOKEN = env.get("WHATSAPP_CLOUD_ACCESS_TOKEN", "")
WABA_ID = env.get("META_WABA_ID", "")
PHONE_NUMBER_ID = env.get("WHATSAPP_PHONE_NUMBER_ID", "")

TEMPLATES = [
    # ── Fresh Lead Welcome (Intake) ──────────────────────────────────────────
    {
        "name": "aa_freshlead_welcome_v1",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "*Nationwide Data Engineering + GenAI Program*\n\nHi {{1}},\n\nAt Analytics Avenue, our team of Data Scientists, Data Engineers, and GenAI experts — who have worked with international brands across 11+ sectors — are committed to building the next generation of Data and AI professionals. 🌍\n\nThrough our nationwide Data Analytics, Data Engineering, and AI programs, we empower 150+ aspiring professionals every year to gain real opportunities in AI.\n\nTo know more about us: 👉 https://analyticsavenue.in\n\n*Can you please brief me about your profile?* 😊\n\nRegards,\n{{2}} | Data Consultant\nAnalytics Avenue",
                "example": {
                    "body_text": [["John", "Vetri"]]
                }
            }
        ]
    },
    # ── Fresh Lead Follow-Ups ────────────────────────────────────────────────
    {
        "name": "aa_freshlead_day1_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "*Exclusive Meeting with Our Senior Data Scientists Panel*\n\nI'm Vetri data consultant from Analytics Avenue where we successfully empowered 1000+ professionals over the last 3 years. As you’ve expressed interest in our *Data Engineering Integrated with Generative AI Program*, we’d be arranging a personalized consultation with our expert Data Scientists.\n\n📌Registration Link: https://forms.gle/LTCV6yye5a5PhHMLA\n\nRegards,\nAnalytics Avenue"
            }
        ]
    },
    {
        "name": "aa_freshlead_day2_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "Dear {{1}},\nQuick question — are you tired of seeing others land high-paying AI/ML roles while you're still figuring out where to start?\nProfessionals from *10+ Sectors have successfully transitioned into Data Analytics roles through our program from the team of Data Scientists*.\nMany are now working at EY, Amazon, Deloitte, KPMG, PwC, etc..!\n\n📈 *What They Gained:*\n→ Recreated the Data Science projects worked by our data scientists\n→ 3 mode of interview support for career transition\n→ Access to 9 secret Job portals\n📌 Book your consultation with our data scientists team: https://forms.gle/LTCV6yye5a5PhHMLA\n\nRegards,\nAnalytics Avenue",
                "example": {
                    "body_text": [["John"]]
                }
            }
        ]
    },
    {
        "name": "aa_freshlead_day3_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "💔 *Spent ₹1.5 Lakhs on a PG Diploma… But Still Waiting for Your First Opportunity?*\nMany aspirants invest heavily in branded courses but still struggle with practical project guidance, industry exposure, and placement opportunities.\n*Analytics Avenue brings a different approach!*\nLearn directly from experienced Data Science and GenAI professionals working across product-based companies through our Nationwide Generative AI Placement Program.\n📈 *What They Gained:*\n→ Recreated the Data Science projects worked by our data scientists\n→ 3 mode of interview support for career transition\n→ Access to 9 secret Job portals\n📌 Book your consultation with our data scientists team: https://forms.gle/LTCV6yye5a5PhHMLA\n❤️ Don't let your investment end with a certificate. Turn your learning into practical skills and career opportunities!\n🌟 Your success story could be the next one we celebrate."
            }
        ]
    },
    {
        "name": "aa_freshlead_day4_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "Hey {{1}}! 👋\n\n*Technology alone doesn’t create impact, the real value lies in the problems you solve*\n\nOne of our learners — a marketing professional built an AI-powered Marketing analytics dashboard used by 50+ brands just bec of our data scientists guidance over session\n\nHere's what our Gen AI program gives you hands-on practice with:\n✅ Prompt Engineering for real business use cases\n✅ Building AI workflows with tools like LangChain & GPT APIs\n✅ Automating tasks that take hours — done in minutes\n\nThis isn't theory. It's practical, project-based learning from Day 1.\n\n*Book your appointment now with our data scientist panel*",
                "example": {
                    "body_text": [["John"]]
                }
            }
        ]
    },
    {
        "name": "aa_freshlead_day10_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "*Unemployed to a Business Analyst | A Success Story from Analytics Avenue*\n❤️ From Unemployed Graduate to Business Analyst – Vibin Raj’s Journey!\nComing from a rural background at Cuddalore, Vinin remained unemployed for over a year after graduation. One guest lecture by Subramani, Senior Data Scientist, changed his direction.\nAfter 4 months of hands-on Data Analytics training from our nationwide online program, he joined Analytics Avenue and successfully worked as a Business Analyst for 2 years!\n✨ Vibin is just one among many students, professionals, and leaders who have transformed their careers through expert guidance and industry-relevant upskilling.\nWe’ve tried reaching you, but haven’t heard back. We’d love to understand your goals and guide you towards the right opportunities. |  🌐 https://analyticsavenue.in"
            }
        ]
    },
    {
        "name": "aa_freshlead_day14_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "💔 *Laid Off After 5+ Years at TCS. What Next? | Analytics Avenue Success Story*\nMeet Prabhu Srinivas, who faced 6+ months of unemployment following a layoff. Despite having 5+ years of experience in logistics and testing projects, navigating the competitive job market and securing the right opportunity remained a challenge.\nOne Program changed his direction!\nWithin 3 months of joining our *Nationwide Data Analytics Program*, he upskilled, recreated real-world Supply Chain *Analytics projects guided by our Data Scientist Kishore, and secured an opportunity at Ebay with a 40% salary hike!*❤️ *Your experience isn't wasted. Sometimes, you just need the right skills, projects, and guidance*.\n👨‍💻 For the next few days, our Data Scientist panel is available for consultations to identify candidates, guide them through industry-relevant projects, and prepare them for upcoming placement opportunities.\n*Are you ready to participate in our upcoming placements?*\nEnroll Now: https://forms.gle/LTCV6yye5a5PhHMLA"
            }
        ]
    },
    {
        "name": "aa_freshlead_day25_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "💔 *Maithreyan Success Story at Analytics Avenue*\nDespite investing heavily in a leading training institute, he struggled to bridge the gap between online learning and real-world industry expectations and his resume not even shortlisted for any interviews\nAfter joining our Nationwide Data Analytics Program, Maithreyan secured an opportunity with a leading automobile company in Saudi Arabia just because of the projects he worked under our experts panel and ! 🌍\nMany aspirants are working towards their career goals through our Nationwide Generative AI Placement Program, learning directly from experienced Data Scientists and building industry-relevant projects.\nDon't just collect certificates. Build skills, do projects under right mentors for a better opportunity\n*Are you ready to participate in our upcoming placements?*\nEnroll Now: https://forms.gle/LTCV6yye5a5PhHMLA"
            }
        ]
    },
    {
        "name": "aa_freshlead_day40_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "*Technology alone doesn’t create impact, the real value lies in the problems you solve*\n\nOne of our learners — a marketing professional built an AI-powered Marketing analytics dashboard used by 50+ brands just bec of our data scientists guidance over session\n\nHere's what our Gen AI program gives you hands-on practice with:\n✅ AI Automation for real business use cases\n✅ Building AI workflows with tools like LangChain & GPT APIs\n✅ Automating tasks that take hours — done in minutes\n✅Placement opportunities with 8  to 20 LPA\n\nThis isn't theory. It's practical, project-based learning from Day 1.\n\n*Are you ready to participate in our upcoming placements?*\nEnroll Now: https://forms.gle/LTCV6yye5a5PhHMLA\nAnalytics Avenue — Learn from Experts. Build Real Projects. Move Forward with Confidence."
            }
        ]
    },
    # ── Presentation Schedule Follow-Ups ─────────────────────────────────────
    {
        "name": "aa_pres_sched_day1_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "Hey {{1}}\n\nAmazing — you just booked your *Analytics Avenue Gen AI Presentation!*\n Be ready to get interact with Data Scientists who worked with 15+ International brands\n*Here's a sneak peek of what we'll cover*\n\n🔹 Discuss about our 120 days planner\n🔹 LIVE interaction with Senior data scientist panel\n🔹 Career paths, salary benchmarks & success stories demo\n🔹 Your personalised learning roadmap and data prescription\n🔹 Identify the placement opportunities for you\n\nit's a *knowledge session* that could reframe your entire career. 🔥\n\n*Do you have any doubts pls ask we will guide you*\n\nRegards,\nAnalytics Avenue",
                "example": {
                    "body_text": [["John"]]
                }
            }
        ]
    },
    {
        "name": "aa_pres_sched_day2_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "Hi {{1}} 👋\n\nJust *2 days* until your presentation with Analytics Avenue! 🚀\n\n💡 Did you know?\nCompanies are actively paying *₹8–25 LPA* for Gen AI roles right now — and the talent gap is only growing.\n\nWe'll show you EXACTLY how to position yourself for these roles in our session.\n\n📌 Quick Reminder:\n📅 {{2}} | 🕐 {{3}} | 🔗 {{4}}\n\nAnything you'd like us to cover specifically? Drop your questions below — our expert will address them live! 💬\n\nSee you soon! 🙌 — {{5}}",
                "example": {
                    "body_text": [["John", "27th Aug", "6:00 PM IST", "https://meet.google.com/xyz-abc", "Avy"]]
                }
            }
        ]
    },
    {
        "name": "aa_pres_sched_day3_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "💔 Laid Off After 5+ Years at TCS. What Next? | Analytics Avenue Success Story\nMeet Prabhu Srinivas, who faced 6+ months of unemployment following a layoff. Despite having 5+ years of experience in logistics and testing projects, navigating the competitive job market and securing the right opportunity remained a challenge.\n*One Program changed his direction! Already twice you missed it, don't miss it now Shall I loop you for the upcoming consultation?*\nWithin 3 months of joining our *Nationwide Data Analytics Program*, he upskilled, recreated real-world Supply Chain *Analytics projects guided by our Data Scientist Kishore, and secured an opportunity at Ebay with a 40% salary hike!*❤️ *Your experience isn't wasted. Sometimes, you just need the right skills, projects, and guidance*.\n👨‍💻 For the next few days, our Data Scientist panel is available for consultations to identify candidates, guide them through industry-relevant projects, and prepare them for upcoming placement opportunities."
            }
        ]
    },
    {
        "name": "aa_pres_done_day4_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "🔔 *TODAY'S THE DAY, {{1}}!*\n\nYour *Analytics Avenue Gen AI Presentation* is happening TODAY! 🚀\n\n🕐 Time: {{2}} (Starting in {{3}} hours)\n🔗 Join here: {{4}}\n\nOur AI expert is fired up and ready to go — all for YOU.\n\nThis could genuinely be the best career hour you invest this year. Don't let anything get in the way. 💪\n\nSee you in a bit! 👋\n\n— Team Analytics Avenue | Reply *HELP* if you need any assistance joining.",
                "example": {
                    "body_text": [["John", "6:00 PM IST", "2", "https://meet.google.com/xyz-abc"]]
                }
            }
        ]
    },
    {
        "name": "aa_pres_sched_day5_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "Hey {{1}} ⏰\n\n*Meet Subramani – Data Scientist* who has worked with 15+ International Brands and empowered 1,000+ professionals across India to transition into Data Analytics!\n📢 Students, Working Professionals, PhD Scholars, IT Professionals & Leadership Profiles got their personalized career consultation, expert feedback, and guidance to the right learning batches aligned with their placement goals.\n⏳ Shall we book your consultation based on Data Scientist’s availability by today or tomorrow?\nFor more info look into our website: analyticsavenue.in",
                "example": {
                    "body_text": [["John"]]
                }
            }
        ]
    },
    {
        "name": "aa_pres_sched_day10_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "*Technology alone doesn’t create impact, the real value lies in the problems you solve*\n\nOne of our learners — a marketing professional built an AI-powered Marketing analytics dashboard used by 50+ brands just because of our data scientists guidance over session\n\nHere's what our Gen AI program gives you hands-on practice with:\n✅ AI Automation for real business use cases\n✅ Building AI workflows with tools like LangChain & GPT APIs\n✅ Automating tasks that take hours — done in minutes\n✅Placement opportunities with 8  to 20 LPA\n\nThis isn't a theory. It's practical, project-based learning from Day 1.\n\n*Are you ready to participate in our upcoming placements?*\nEnroll Now: https://forms.gle/LTCV6yye5a5PhHMLA\nAnalytics Avenue — Learn from Experts. Build Real Projects. Move Forward with Confidence."
            }
        ]
    },
    {
        "name": "aa_pres_sched_day14_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "This will be last *2 days* Our National level Data Scientist Panel is available for the free consultation\n\n💡 Did you know?\nCompanies are actively paying *₹8–25 LPA* for Gen AI roles right now — and the talent gap is only growing.\n\n80% of the enrolled aspirants have attended the consultation and booked their respective slots for upcoming placement training\n\nThis 30 min discussion will open your gateway to Data Analytics journey.\n\nCan I create the access for the consultation?\n\nRegards,\nAnalytics Avenue"
            }
        ]
    },
    {
        "name": "aa_pres_sched_day30_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "💔 *Maithreyan Success Story at Analytics Avenue*\nDespite investing heavily in a leading training institute, he struggled to bridge the gap between online learning and real-world industry expectations and his resume not even shortlisted for any interviews\nAfter joining our Nationwide Data Analytics Program, Maithreyan secured an opportunity with a leading automobile company in Saudi Arabia just because of the projects he worked under our experts panel and ! 🌍\nMany aspirants are working towards their career goals through our Nationwide Generative AI Placement Program, learning directly from experienced Data Scientists and building industry-relevant projects.\nDon't just collect certificates. Build skills, do projects under right mentors for a better opportunity\n*Are you ready to participate in our upcoming placements?*\nEnroll Now: https://forms.gle/LTCV6yye5a5PhHMLA\n🌐 https://analyticsavenue.in"
            }
        ]
    },
    # ── Call Not Picked Follow-Ups ───────────────────────────────────────────
    {
        "name": "aa_call_not_picked",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "Hi {{1}} 👋\n\nI just tried calling you but couldn't get through — hope you're doing well!\n\nI'm {{2}} from *Analytics Avenue* reaching out about your interest in our *Gen AI Program.*\n\nNo worries — let's connect at your convenience! 😊\n\n⏰ When's a good time for a 10-minute chat?\n👇 Just drop a time slot below and I'll call you right then.\n\nOr if you prefer, I can share all the details over WhatsApp — just reply *DETAILS* and I'll send everything!\n\nRegards,\nanalyticsavenue.in",
                "example": {
                    "body_text": [["John", "Vetri"]]
                }
            }
        ]
    },
    {
        "name": "aa_call_not_picked_day1",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "Hi {{1}} 👋\n\nI just tried calling you but couldn't get through — hope you're doing well!\n\nI'm {{2}} from *Analytics Avenue* reaching out about your interest in our *Gen AI Program.*\n\nNo worries — let's connect at your convenience! 😊\n\n⏰ When's a good time for a 10-minute chat?\n👇 Just drop a time slot below and I'll call you right then.\n\nOr if you prefer, I can share all the details over WhatsApp — just reply *DETAILS* and I'll send everything!\n\nRegards,\nanalyticsavenue.in",
                "example": {
                    "body_text": [["John", "Vetri"]]
                }
            }
        ]
    },
    {
        "name": "aa_call_not_picked_day3",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "*Technology alone doesn’t create impact, the real value lies in the problems you solve*\n\nOne of our learners — a marketing professional built an AI-powered Marketing analytics dashboard used by 50+ brands just because of our data scientists guidance over session\n\nHere's what our Gen AI program gives you hands-on practice with:\n✅ AI Automation for real business use cases\n✅ Building AI workflows with tools like LangChain & GPT APIs\n✅ Automating tasks that take hours — done in minutes\n✅Placement opportunities with 8  to 20 LPA\n\nThis isn't a theory. It's practical, project-based learning from Day 1.\n\n*Are you ready to participate in our upcoming placements?*\nEnroll Now: https://forms.gle/LTCV6yye5a5PhHMLA\nAnalytics Avenue — Learn from Experts. Build Real Projects. Move Forward with Confidence."
            }
        ]
    },
    {
        "name": "aa_call_not_picked_day7",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "We’re identifying talented candidates for our upcoming Data Science & Generative AI Placement Batches across 7+ sectors, including *BFSI, Manufacturing, Healthcare, Finance, Supply Chain, Biotech & Marketing*.\nI need your background details. Whether you have technical or non-technical experience, we’ll help identify suitable projects and training plans aligned with your profile.\n Reply to this message with your current role, previous experience, or domain of expertise.\nLet’s map your experience to the right projects and career opportunities!\nRegards,\nanalyticsavenue.in\nPlacement Team"
            }
        ]
    },
    {
        "name": "aa_call_not_picked_day14",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "*Final Call for an upcoming placement training*\nAt Analytics Avenue, we’re a fast-growing AI startup working across multiple sectors, connected with a 5,000+ strong data community and industry HRs and leadership professionals.\nOur Generative AI program helps both technical and non-technical professionals build industry-relevant skills and work on real-world projects and acquire opportunities in 15+ Sectors for various analytical role\n👨‍💻 Subramani – Data Scientist is available for consultations over the next 7–10 days to identify potential talent and align profiles with suitable projects and career opportunities.\n📞 We’ve tried reaching you multiple times but haven’t received a response yet.\nKindly go through it to know more\n🌐 Website: https://analyticsavenue.in\n🔗 LinkedIn: Search Subramani – Data Scientist"
            }
        ]
    },
    {
        "name": "aa_call_not_picked_day30",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "💔 *Maithreyan Success Story at Analytics Avenue*\nDespite investing heavily in a leading training institute, he struggled to bridge the gap between online learning and real-world industry expectations and his resume not even shortlisted for any interviews\nAfter joining our Nationwide Data Analytics Program, Maithreyan secured an opportunity with a leading automobile company in Saudi Arabia just because of the projects he worked under our experts panel and ! 🌍\nMany aspirants are working towards their career goals through our Nationwide Generative AI Placement Program, learning directly from experienced Data Scientists and building industry-relevant projects.\nDon't just collect certificates. Build skills, do projects under right mentors for a better opportunity\n*Are you ready to participate in our upcoming placements?*\nEnroll Now: https://forms.gle/LTCV6yye5a5PhHMLA\n🌐 https://analyticsavenue.in"
            }
        ]
    },
    # ── Fee Pending Reminders ────────────────────────────────────────────────
    {
        "name": "aa_fee_pending_reminder",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "Hi {{1}} 😊\n\nThis is a gentle reminder that your *Analytics Avenue Gen AI Program* fee is currently pending.\n\n💳 Amount Due: ₹{{2}}\n📅 Due Date: {{3}}\n🔗 Pay Securely: {{4}}\n\nWe want to make sure your learning journey continues without any interruption! 🙏\n\nIf you're facing any challenges or would prefer a payment plan / EMI, please let me know — we're always flexible for our students.\n\nJust reply here and I'll sort it for you personally. 💬\n\n— Team Analytics Avenue | Contact: {{5}} (Student Support)",
                "example": {
                    "body_text": [["John", "25,000", "30th Aug", "https://rzp.io/l/analyticsavenue", "+91 98408 09548"]]
                }
            }
        ]
    },
    {
        "name": "aa_fee_pending_day2_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "Hey {{1}} ⚠️\n\nYour *Analytics Avenue program fee* has been pending for about 2 weeks now.\n\nWe completely understand — life gets busy and finances need planning. 💛\n\nBut we'd genuinely hate for you to lose your batch seat and progress over a payment delay.\n\n🤝 Here's what I can do for you:\n✅ Arrange an easy EMI plan\n✅ Explore scholarship options\n✅ Request a deferred payment date from our finance team\n\nI'll personally speak to the team for you — just reply *HELP* and let's solve this together.\n\n⏳ I can hold your seat for *3 more days* max.\n\n— {{2}} | Analytics Avenue 🙏",
                "example": {
                    "body_text": [["John", "Avy"]]
                }
            }
        ]
    },
    {
        "name": "aa_fee_pending_day4_followup",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "Hi {{1}},\n\nI wanted to reach out personally — your *Analytics Avenue Gen AI Program fee* has been outstanding for over a month now. 🙏\n\nI know this message might feel uncomfortable, and I apologise if I've reached out at a bad time.\n\nBut I care about your learning journey and want to find a way forward for you.\n\n📞 Can we schedule a quick 5-minute call this week to discuss this?\n\nI promise — no pressure, just a conversation to understand how we can help.\n\nPlease reply with a time that works for you. We're here to support, not judge. 💛\n\n— {{2}} | Analytics Avenue Student Support",
                "example": {
                    "body_text": [["John", "Avy"]]
                }
            }
        ]
    },
    # ── Won Lead Onboarding ──────────────────────────────────────────────────
    {
        "name": "aa_won_onboarding_v3",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "🎊 *Welcome to Analytics Avenue, {{1}}!*\n\nYou just made one of the BEST decisions of your career. Seriously. 🚀\n\nHere's your onboarding checklist:\n\n1️⃣ 📧 Check your email for portal access details\n2️⃣ 👥 Join your Batch Community: {{2}}\n3️⃣ 📅 First Live Class: {{3}} at {{4}}\n4️⃣ 📚 Pre-reading material: {{5}}\n5️⃣ 📞 Your personal mentor: {{6}} | {{7}}\n\nWe can't wait to see you go from student to *AI professional!* 💪🤖\n\nAny questions at all — I'm right here. 😊\n\n— {{8}} | Analytics Avenue\n*Let the journey begin!* 🌟",
                "example": {
                    "body_text": [["John", "https://chat.whatsapp.com/ABC123xyz", "1st Sept", "7:00 PM IST", "https://analyticsavenue.in/prep", "Dr. Rajesh", "+91 98408 09548", "Avy"]]
                }
            }
        ]
    },
    {
        "name": "aa_won_onboarding_v4",
        "category": "MARKETING",
        "language": "en_US",
        "components": [
            {
                "type": "BODY",
                "text": "🎊 *Welcome to Analytics Avenue, {{1}}!*\n\nYou just made one of the BEST decisions of your career. Seriously. 🚀\n\nHere's your onboarding checklist:\n\n1️⃣ 📧 Check your email for portal access details\n2️⃣ 👥 Join your Batch Community: {{2}}\n3️⃣ 📅 First Live Class: {{3}} at {{4}}\n4️⃣ 📚 Pre-reading material: {{5}}\n5️⃣ 📞 Your personal mentor: {{6}} | {{7}}\n\nWe can't wait to see you go from student to *AI professional!* 💪🤖\n\nAny questions at all — I'm right here. 😊\n\n— {{8}} | Analytics Avenue\n*Let the journey begin!* 🌟",
                "example": {
                    "body_text": [["John", "https://chat.whatsapp.com/ABC123xyz", "1st Sept", "7:00 PM IST", "https://analyticsavenue.in/prep", "Dr. Rajesh", "+91 98408 09548", "Avy"]]
                }
            }
        ]
    }
]

def fetch_existing_templates():
    url = f"https://graph.facebook.com/v21.0/{WABA_ID}/message_templates?limit=100"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"})
    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return {t["name"]: t for t in data.get("data", [])}
    except Exception as e:
        print(f"Error fetching existing templates: {e}")
        return {}

def create_template(template_data):
    url = f"https://graph.facebook.com/v21.0/{WABA_ID}/message_templates"
    data_bytes = json.dumps(template_data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data_bytes,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json"
        }
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8")
        return {"error": e.code, "message": err_body}
    except Exception as e:
        return {"error": "exception", "message": str(e)}

def main():
    print("=" * 70)
    print(f"Meta WABA ID: {WABA_ID}")
    print(f"Total Templates to process: {len(TEMPLATES)}")
    print("=" * 70)

    existing = fetch_existing_templates()
    print(f"Found {len(existing)} existing templates on Meta WABA account.\n")

    results = []

    for tmpl in TEMPLATES:
        name = tmpl["name"]
        if name in existing:
            current_status = existing[name].get("status", "UNKNOWN")
            template_id = existing[name].get("id", "N/A")
            category = existing[name].get("category", "MARKETING")
            print(f"[ALREADY EXISTS] {name:32} | ID: {template_id} | Status: {current_status} | Category: {category}")
            results.append({
                "name": name,
                "id": template_id,
                "status": current_status,
                "category": category,
                "action": "existed"
            })
        else:
            print(f"[CREATING] {name:32} ...")
            resp = create_template(tmpl)
            if "error" in resp:
                print(f"[FAILED] {name} -> Error: {resp}")
                results.append({
                    "name": name,
                    "id": "N/A",
                    "status": "FAILED",
                    "error": resp,
                    "action": "failed"
                })
            else:
                template_id = resp.get("id", "N/A")
                status = resp.get("status", "PENDING")
                category = resp.get("category", tmpl["category"])
                print(f"[SUBMITTED] {name:32} | ID: {template_id} | Status: {status} | Category: {category}")
                results.append({
                    "name": name,
                    "id": template_id,
                    "status": status,
                    "category": category,
                    "action": "created"
                })
        time.sleep(0.3)

    print("\n" + "=" * 70)
    print("Fetching live Meta statuses...")
    print("=" * 70)

    updated_existing = fetch_existing_templates()
    print("\n--- FINAL META TEMPLATE STATUS REPORT ---")
    active_count = 0
    pending_count = 0
    rejected_count = 0

    for tmpl in TEMPLATES:
        name = tmpl["name"]
        meta_info = updated_existing.get(name)
        if meta_info:
            status = meta_info.get("status")
            tmpl_id = meta_info.get("id")
            cat = meta_info.get("category")
            if status == "APPROVED":
                active_count += 1
                status_icon = "[APPROVED / ACTIVE]"
            elif status == "PENDING":
                pending_count += 1
                status_icon = "[PENDING REVIEW]"
            elif status == "REJECTED":
                rejected_count += 1
                status_icon = "[REJECTED]"
            else:
                status_icon = f"[{status}]"
            print(f"- {name:32} | ID: {tmpl_id:18} | Cat: {cat:9} | Status: {status_icon}")
        else:
            print(f"- {name:32} | ID: N/A                | Status: [NOT FOUND]")

    print("\nSummary:")
    print(f"  Total Processed  : {len(TEMPLATES)}")
    print(f"  Approved / Active: {active_count}")
    print(f"  Pending Review   : {pending_count}")
    print(f"  Rejected         : {rejected_count}")
    print("=" * 70)

if __name__ == "__main__":
    main()
