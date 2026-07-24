
-- Consolidated compliance report (from Consolidated_Compliance_Report_23july2026.xlsx)
CREATE TABLE IF NOT EXISTS consolidated_compliance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_name TEXT,
    manufacturer_name TEXT,
    manufacturer_partnumber TEXT,
    manufacturer_description TEXT,
    lifecycle_status TEXT,
    stock_position TEXT,
    supply_leadtime TEXT,
    rohs3_status TEXT,
    reach_svhc_status TEXT,
    ca_prop_65_status TEXT,
    tsca_status TEXT,
    pfas_status TEXT,
    singapore_nea_status TEXT,
    canada_pfas_status TEXT
);

CREATE INDEX IF NOT EXISTS idx_cc_partnumber
    ON consolidated_compliance (manufacturer_partnumber);
CREATE INDEX IF NOT EXISTS idx_cc_manufacturer
    ON consolidated_compliance (manufacturer_name);
CREATE INDEX IF NOT EXISTS idx_cc_customer
    ON consolidated_compliance (customer_name);
CREATE INDEX IF NOT EXISTS idx_cc_lifecycle
    ON consolidated_compliance (lifecycle_status);
