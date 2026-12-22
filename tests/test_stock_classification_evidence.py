import unittest

from exit_policy import classify_asset, exit_policy_for


class ProfileEquityIsStockEvidence(unittest.TestCase):
    def test_an_equity_profile_names_a_stock_with_quote_type_evidence(self):
        row = dict(asset_type="stock_or_etf", name="Mattel",
                   company_analysis=dict(quote_type="equity"))
        self.assertEqual(classify_asset(row), ("stock", "quote_type"))
        self.assertEqual(exit_policy_for(row).stop_pct, 0.03)

    def test_fund_evidence_still_wins_over_an_equity_profile(self):
        for row in (dict(asset_type="etf", company_analysis=dict(quote_type="EQUITY")),
                    dict(name="KODEX 200", company_analysis=dict(quote_type="EQUITY")),
                    dict(company_analysis=dict(quote_type="EQUITY", instrument_class="listed_fund")),
                    dict(name="SPDR S&P 500 ETF", company_analysis=dict(quote_type="EQUITY"))):
            self.assertEqual(classify_asset(row)[0], "fund", row)

    def test_a_row_without_class_evidence_stays_unclassified(self):
        for row in (dict(name="지니언스"), dict(company_analysis=None),
                    dict(company_analysis=dict(quote_type="")), dict(company_analysis="EQUITY")):
            self.assertEqual(classify_asset(row), ("stock", "unclassified"), row)


if __name__ == "__main__":
    unittest.main()
