"""Builds small synthetic XBRL instances shaped like NSE Integrated Filings (for tests only)."""


def make_xbrl(symbol="AAA", q_start="2026-07-01", end="2026-09-30", ytd_start="2026-04-01",
              basis="Consolidated", revenue=10e9, pat=1e9, eps=10.0, assets=5e10, liabilities=3e10,
              equity=2e10, paid_up=1e9, face=10.0):
    bs = ""
    if assets is not None:
        bs = (f'<in-capmkt:Assets contextRef="OneI" unitRef="INR" decimals="-5">{assets:.0f}</in-capmkt:Assets>'
              f'<in-capmkt:Liabilities contextRef="OneI" unitRef="INR" decimals="-5">{liabilities:.0f}</in-capmkt:Liabilities>'
              f'<in-capmkt:Equity contextRef="OneI" unitRef="INR" decimals="-5">{equity:.0f}</in-capmkt:Equity>')
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
  xmlns:in-capmkt="http://www.sebi.gov.in/xbrl/test/in-capmkt" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
 <xbrli:context id="OneD"><xbrli:entity><xbrli:identifier scheme="http://www.nseindia.com">{symbol}</xbrli:identifier></xbrli:entity>
  <xbrli:period><xbrli:startDate>{q_start}</xbrli:startDate><xbrli:endDate>{end}</xbrli:endDate></xbrli:period></xbrli:context>
 <xbrli:context id="FourD"><xbrli:entity><xbrli:identifier scheme="http://www.nseindia.com">{symbol}</xbrli:identifier></xbrli:entity>
  <xbrli:period><xbrli:startDate>{ytd_start}</xbrli:startDate><xbrli:endDate>{end}</xbrli:endDate></xbrli:period></xbrli:context>
 <xbrli:context id="OneI"><xbrli:entity><xbrli:identifier scheme="http://www.nseindia.com">{symbol}</xbrli:identifier></xbrli:entity>
  <xbrli:period><xbrli:instant>{end}</xbrli:instant></xbrli:period></xbrli:context>
 <xbrli:context id="SegD"><xbrli:entity><xbrli:identifier scheme="http://www.nseindia.com">{symbol}</xbrli:identifier>
  <xbrli:segment><xbrldi:explicitMember dimension="in-capmkt:SegmentsAxis">in-capmkt:Seg1</xbrldi:explicitMember></xbrli:segment></xbrli:entity>
  <xbrli:period><xbrli:startDate>{q_start}</xbrli:startDate><xbrli:endDate>{end}</xbrli:endDate></xbrli:period></xbrli:context>
 <in-capmkt:RevenueFromOperations contextRef="SegD" unitRef="INR" decimals="-5">123</in-capmkt:RevenueFromOperations>
 <in-capmkt:Symbol contextRef="OneD">{symbol}</in-capmkt:Symbol>
 <in-capmkt:DateOfStartOfReportingPeriod contextRef="OneD">{q_start}</in-capmkt:DateOfStartOfReportingPeriod>
 <in-capmkt:DateOfEndOfReportingPeriod contextRef="OneD">{end}</in-capmkt:DateOfEndOfReportingPeriod>
 <in-capmkt:NatureOfReportStandaloneConsolidated contextRef="OneD">{basis}</in-capmkt:NatureOfReportStandaloneConsolidated>
 <in-capmkt:RevenueFromOperations contextRef="OneD" unitRef="INR" decimals="-5">{revenue:.0f}</in-capmkt:RevenueFromOperations>
 <in-capmkt:RevenueFromOperations contextRef="FourD" unitRef="INR" decimals="-5">{2 * revenue:.0f}</in-capmkt:RevenueFromOperations>
 <in-capmkt:Income contextRef="OneD" unitRef="INR" decimals="-5">{revenue * 1.02:.0f}</in-capmkt:Income>
 <in-capmkt:Expenses contextRef="OneD" unitRef="INR" decimals="-5">{revenue * 0.88:.0f}</in-capmkt:Expenses>
 <in-capmkt:ProfitBeforeTax contextRef="OneD" unitRef="INR" decimals="-5">{pat * 1.33:.0f}</in-capmkt:ProfitBeforeTax>
 <in-capmkt:TaxExpense contextRef="OneD" unitRef="INR" decimals="-5">{pat * 0.33:.0f}</in-capmkt:TaxExpense>
 <in-capmkt:ProfitLossForPeriod contextRef="OneD" unitRef="INR" decimals="-5">{pat:.0f}</in-capmkt:ProfitLossForPeriod>
 <in-capmkt:ProfitLossForPeriod contextRef="FourD" unitRef="INR" decimals="-5">{2 * pat:.0f}</in-capmkt:ProfitLossForPeriod>
 <in-capmkt:BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations contextRef="OneD" unitRef="INRPerShare" decimals="2">{eps}</in-capmkt:BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations>
 <in-capmkt:PaidUpValueOfEquityShareCapital contextRef="OneD" unitRef="INR" decimals="-5">{paid_up:.0f}</in-capmkt:PaidUpValueOfEquityShareCapital>
 <in-capmkt:FaceValueOfEquityShareCapital contextRef="OneD" unitRef="INRPerShare" decimals="0">{face}</in-capmkt:FaceValueOfEquityShareCapital>
 <in-capmkt:ExceptionalItemsBeforeTax contextRef="OneD" unitRef="INR" xsi:nil="true"/>
 {bs}
</xbrli:xbrl>""".encode()
