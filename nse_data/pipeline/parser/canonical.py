"""Canonical concept -> candidate XBRL element local-names (first one found wins).

Names follow the SEBI/NSE Ind AS financial-results taxonomies. VERIFY and extend them using the
taxonomy xlsx files on NSE's XBRL portal (banks / NBFCs / insurers use different element names).
"""
CANDIDATES = {
    "revenue":            ["RevenueFromOperations"],
    "other_income":       ["OtherIncome"],
    "total_income":       ["Income", "TotalIncome"],
    "total_expenses":     ["Expenses", "TotalExpenses"],
    "finance_costs":      ["FinanceCosts"],
    "depreciation":       ["DepreciationDepletionAndAmortisationExpense", "DepreciationAndAmortisationExpense"],
    "exceptional_items":  ["ExceptionalItemsBeforeTax", "ExceptionalItems"],
    "pbt":                ["ProfitBeforeTax", "ProfitLossBeforeTax"],
    "tax":                ["TaxExpense"],
    "net_profit":         ["ProfitLossForPeriod", "ProfitLossForThePeriod",
                           "ProfitLossAfterTaxAndExtraordinaryItems", "ProfitLossAfterTax"],
    "net_profit_owners":  ["ProfitOrLossAttributableToOwnersOfParent", "ProfitLossAttributableToOwnersOfParent"],
    "eps_basic":          ["BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations",
                           "BasicEarningsLossPerShareFromContinuingOperations",
                           "BasicEarningsPerShareAfterExtraordinaryItems"],
    "eps_diluted":        ["DilutedEarningsLossPerShareFromContinuingAndDiscontinuedOperations",
                           "DilutedEarningsLossPerShareFromContinuingOperations",
                           "DilutedEarningsPerShareAfterExtraordinaryItems"],
    "paid_up_capital":    ["PaidUpValueOfEquityShareCapital"],
    "face_value":         ["FaceValueOfEquityShareCapital"],
    # balance sheet (half-yearly: Sep & Mar filings) and cash flow
    "total_assets":       ["Assets", "TotalAssets"],
    "total_equity":       ["Equity", "EquityAttributableToOwnersOfParent", "TotalEquity"],
    "total_liabilities":  ["Liabilities", "TotalLiabilities"],
    "cash_from_ops":      ["CashFlowsFromUsedInOperatingActivities"],
    # inputs for F-Score / Z-Score / M-Score (pipeline/scores.py). Balance-sheet items come from the
    # half-yearly Statement of Assets and Liabilities (Sep & Mar filings). VERIFY these names
    # against a real filing / the NSE Ind AS taxonomy before relying on the scores.
    "current_assets":     ["CurrentAssets", "TotalCurrentAssets"],
    "current_liabilities": ["CurrentLiabilities", "TotalCurrentLiabilities"],
    "trade_receivables":  ["TradeReceivablesCurrent", "CurrentTradeReceivables", "TradeReceivables"],
    "ppe":                ["PropertyPlantAndEquipment", "PropertyPlantAndEquipmentNet"],
    "lt_borrowings":      ["BorrowingsNoncurrent", "NoncurrentBorrowings", "LongTermBorrowings"],
    "other_equity":       ["OtherEquity", "ReservesAndSurplus"],   # retained-earnings proxy (Altman X2)
    "cost_of_materials":  ["CostOfMaterialsConsumed"],
    "purchases_stock":    ["PurchasesOfStockInTrade"],
    "inventory_change":   ["ChangesInInventoriesOfFinishedGoodsWorkInProgressAndStockInTrade"],
    "employee_expense":   ["EmployeeBenefitExpense", "EmployeeBenefitsExpense"],
    "other_expenses":     ["OtherExpenses"],
    # inputs for value / quality / DCF metrics (pipeline/metrics.py). VERIFY as above.
    "capex":              ["PurchaseOfPropertyPlantAndEquipment",
                           "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"],
    "cash":               ["CashAndCashEquivalents", "CashAndCashEquivalentsAtEndOfPeriod"],
    "st_borrowings":      ["BorrowingsCurrent", "CurrentBorrowings", "ShortTermBorrowings"],
    # banks (extend: NPAs, CASA, capital adequacy from the banking taxonomy)
    "interest_earned":    ["InterestEarned"],
    "interest_expended":  ["InterestExpended"],
}

META = {
    "period_start": ["DateOfStartOfReportingPeriod"],
    "period_end":   ["DateOfEndOfReportingPeriod"],
    "basis":        ["NatureOfReportStandaloneConsolidated"],
    "symbol":       ["Symbol", "NSESymbol"],
}

CORE_COVERAGE = ["total_income", "total_expenses", "pbt", "tax", "net_profit", "eps_basic"]
