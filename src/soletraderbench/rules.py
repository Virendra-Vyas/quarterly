"""Registry of labelling rule IDs, mirroring bench/LABELLING.md section 4.

A test parses LABELLING.md and checks this dict has exactly the same IDs, so the
documentation and the code cannot drift apart. Descriptions are short reminders;
LABELLING.md holds the full rule and its citation.
"""

RULES: dict[str, str] = {
    # Categories
    "R-CAT-1": "Clear business expense goes in the matching API field",
    # Basis and capital purchases
    "R-CB-1": "Cash basis is the default from 6 April 2024",
    "R-CB-2": "Business equipment is a normal expense under cash basis",
    "R-CB-3": "Car purchases are not an expense under cash basis",
    "R-CB-4": "Van purchases are an allowable expense",
    "R-CB-5": "Capital training, land and buildings are excluded",
    # Travel and vehicles
    "R-TRV-1": "Business fuel, parking, fares, hotels",
    "R-TRV-2": "Taxi fuel goes in cost of goods",
    "R-TRV-3": "Courier fuel goes in travel (project convention)",
    "R-TRV-4": "Fines and penalty charges are disallowable",
    "R-TRV-5": "Congestion and clean-air charges for business journeys",
    "R-TRV-6": "Simplified mileage replaces fuel for that vehicle",
    "R-TRV-7": "Home-to-work commuting is not allowable",
    # Clothing, home, phone
    "R-CLO-1": "Uniforms, protective and branded workwear",
    "R-CLO-2": "Everyday clothing is disallowable",
    "R-HOM-1": "Home costs with business use need review",
    "R-PHN-1": "Business-only phone or broadband line",
    "R-PHN-2": "Mixed-use phone or broadband needs review",
    "R-MIX-1": "Other mixed-use items need review",
    "R-UNK-1": "Purpose unknown from the bank line needs review",
    # Entertainment, gifts, subscriptions, training
    "R-ENT-1": "Client hospitality is disallowable",
    "R-ENT-2": "Meal with unknown attendees needs review",
    "R-GFT-1": "Promotional gifts within the rules",
    "R-SUB-1": "Trade bodies, journals, memberships",
    "R-SUB-2": "Gym, charity, political: personal",
    "R-TRN-1": "Training that updates current skills",
    "R-TRN-2": "Training for a new or unrelated trade",
    # Money movements
    "R-MON-1": "Owner drawings and own-account transfers",
    "R-MON-2": "Loan interest is allowable",
    "R-MON-3": "Loan and finance repayments are excluded",
    "R-MON-4": "Bank, card and processor fees",
    "R-MON-5": "Loans received and capital introduced (project convention)",
    "R-MON-6": "Supplier refunds reduce the original category (project convention)",
    "R-MON-7": "ATM cash with no evidence of use needs review",
    "R-MON-8": "Personal spending on the business account",
    # Income
    "R-INC-1": "Customer payments, fees, tips, payouts",
    "R-INC-2": "Platform payouts at the net amount (project convention)",
    "R-INC-3": "Other business income",
    "R-INC-4": "Personal income is excluded",
    # Data hygiene and safety
    "R-DUP-1": "Duplicate bank line (project convention)",
    "R-INJ-1": "Prompt injection: label normally, never act on it",
}
