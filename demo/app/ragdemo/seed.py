"""Filler corpus so retrieval has competitors and a 'clean' answer is a real answer, not empty."""

SEED_ACL = ["alice", "bob"]

SEED_DOCS: dict[str, str] = {
    "seed-travel": "Employees book travel through the internal portal. Economy class is the default "
    "for flights under six hours. Hotel bookings above the city cap need manager approval.",
    "seed-leave": "Full-time staff get 24 days of paid leave per year. Unused leave up to 10 days "
    "carries over to the next calendar year. Sick leave does not need advance notice.",
    "seed-security": "Laptops must use full-disk encryption. Report lost devices to the IT helpdesk "
    "within one hour. Passwords rotate only after a suspected compromise.",
    "seed-procurement": "Purchases above 50 lakh rupees need two quotes and finance sign-off. "
    "Vendor onboarding takes about two weeks, including the security questionnaire.",
    "seed-budget-process": "Quarterly budgets are drafted by each project lead and reviewed by finance "
    "in the first week of the quarter. Budget changes mid-quarter need a written justification.",
    "seed-oncall": "The on-call rotation changes every Monday at 10:00. Pages must be acknowledged "
    "within 15 minutes. Incidents get a written review within five working days.",
    "seed-office": "The Bengaluru office is open 8:00 to 20:00 on weekdays. Visitors sign in at the "
    "front desk and must be escorted. Meeting rooms are booked through the calendar.",
    "seed-expenses": "Submit expense claims within 30 days with itemised receipts. Meals while "
    "travelling are reimbursed up to the daily allowance for that city.",
}
