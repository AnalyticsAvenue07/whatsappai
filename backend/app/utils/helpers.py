import re
from datetime import datetime
from typing import Optional

def validate_phone_number(phone: str) -> bool:
    """Validate phone number format"""
    # Remove whatsapp: prefix if present
    if phone.startswith("whatsapp:"):
        phone = phone[9:]
    
    # Basic phone validation (adjust based on your needs)
    pattern = re.compile(r'^\+?[1-9]\d{1,14}$')
    return bool(pattern.match(phone))

def format_phone_number(phone: str) -> str:
    """Format phone number for WhatsApp"""
    if not phone.startswith("whatsapp:"):
        return f"whatsapp:{phone}"
    return phone

def extract_lead_info(data: dict) -> dict:
    """Extract lead information from various formats"""
    lead = {}
    
    # Common field mappings
    mappings = {
        "lead_id": ["lead_id", "id", "leadId", "leadID"],
        "name": ["name", "customer_name", "full_name", "contact_name"],
        "phone": ["phone", "mobile", "contact_no", "phone_number"],
        "email": ["email", "email_address"],
        "status": ["status", "lead_status"],
        "source": ["source", "lead_source"]
    }
    
    for target, sources in mappings.items():
        for source in sources:
            if source in data and data[source]:
                lead[target] = data[source]
                break
    
    return lead

def create_greeting_message(lead_name: str) -> str:
    """Create personalized greeting message for new lead"""
    return f"""🎉 *New Lead Alert!* 🎉

Welcome {lead_name or "New Lead"} to Analytics Avenue!

We're excited to help you with our data analytics and business intelligence solutions. Our team will reach out to you shortly.

*Quick Information:*
• Response time: Within 2 hours
• Support: 24/7 available
• Services: Analytics, BI, Data Visualization

Please feel free to ask any questions!"""

def log_message(level: str, message: str, **kwargs):
    """Custom logging function"""
    timestamp = datetime.now().isoformat()
    log_entry = f"[{timestamp}] {level.upper()}: {message}"
    if kwargs:
        log_entry += f" | {kwargs}"
    print(log_entry)