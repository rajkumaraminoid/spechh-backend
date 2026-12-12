"""Bootstrap admin + optional demo clients/cases (dev only)."""
import logging

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import Case, Client, User
from .security import hash_password
from .services import ids

log = logging.getLogger("lexnote")

DEMO_CLIENTS = [
    ("Rajesh Kumaran", "rajesh.kumaran@example.com", "+91 98400 11223", "Textile Trader", "14, Gandhi Street, Tambaram, Chennai 600045"),
    ("Meenakshi Sundaram", "meenakshi.s@example.com", "+91 98410 55667", "Retired Teacher", "27, Kamarajar Salai, Madurai 625009"),
    ("Arun Prakash", "arun.prakash@example.com", "+91 99620 88990", "Finance Consultant", "5, Lake View Road, Velachery, Chennai 600042"),
    ("Fathima Begum", "fathima.begum@example.com", "+91 90030 22114", "Homemaker", "82, Mount Road, Chennai 600002"),
    ("Karthik Venkatesh", "karthik.v@example.com", "+91 97890 33445", "Shop Owner", "9, Usman Road, T Nagar, Chennai 600017"),
]
DEMO_CASES = [
    (0, "Kumaran vs Ramasamy – Tambaram Land Title", "Adv. Priya Natarajan", "Civil – Property", "District Munsif Court, Tambaram", "In Progress"),
    (1, "Sundaram Family Partition Suit", "Adv. S. Venkatraman", "Civil – Partition", "Principal District Court, Chennai", "Open"),
    (2, "Prakash vs Suresh – Cheque Dishonour", "Adv. Priya Natarajan", "Criminal – NI Act 138", "Metropolitan Magistrate Court, Saidapet", "Open"),
    (3, "Begum – Maintenance Petition", "Adv. Lakshmi Narayanan", "Family – Maintenance", "Family Court, Chennai", "Open"),
    (4, "Venkatesh vs Anwar – Shop Eviction & Arrears", "Adv. Priya Natarajan", "Rent Control / Tenancy", "Small Causes Court, Chennai", "In Progress"),
]


def bootstrap(db: Session):
    s = get_settings()
    if not db.scalar(select(func.count()).select_from(User)):
        db.add(User(email=s.bootstrap_admin_email.lower(), name=s.bootstrap_admin_name, role="admin", title="Senior Advocate",
                    password_hash=hash_password(s.bootstrap_admin_password)))
        db.commit()
        log.warning("Created bootstrap admin %s – change the password immediately.", s.bootstrap_admin_email)
    if s.seed_demo_data and not db.scalar(select(func.count()).select_from(Client)):
        made = []
        for name, email, phone, occ, addr in DEMO_CLIENTS:
            c = Client(id=ids.client_id(db), name=name, email=email, phone=phone, occupation=occ, address=addr)
            db.add(c); made.append(c)
        db.flush()
        for ci, title, adv, typ, court, st in DEMO_CASES:
            db.add(Case(id=f"cs_{ids.next_value(db, 'caseid')}", number=ids.case_number(db), title=title, client_id=made[ci].id,
                        advocate=adv, type=typ, court=court, status=st, description="Demo case."))
        db.commit()
