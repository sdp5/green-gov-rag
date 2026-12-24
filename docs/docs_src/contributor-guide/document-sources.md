# Adding Document Sources

> Contribute to GreenGovRAG by adding new Australian regulatory documents

## Overview

GreenGovRAG uses a **plugin-based architecture** to support different types of government documents. You can contribute by adding entries to the YAML config.

Ingest checks every configured document for changes, so updates need no extra code.

---

## Adding a Document (Good First Issue)

### Step 1: Understand the Config Structure

Documents are configured in `backend/configs/documents_config.yml`. Each entry requires:

**Required fields:**

- `title` - Official document name
- `jurisdiction` - `federal`, `state`, or `local`
- `category` - `legislation`, `regulation`, `guideline`, `building`, `environment`, etc.
- `topic` - Main subject, used for folders and counts (e.g., `biodiversity`, `emissions_reporting`, `planning`)
- `region` - Geographic region
- `sovereign` - Boolean, typically `true` for Australian documents

**Optional fields:**

- `topics` - Every topic the document has rules on, from the list on the question page: `climate`, `emissions`, `biodiversity`, `planning`, `water`, `heritage`, `vegetation`, `development`. Be generous: a topic left out hides the document from people who pick it. Without this field, the document is found under every topic
- `file_topics` - Topics of single files, when an entry holds files on different things. Each link must also be in `download_urls`. Files not listed use the entry's `topics`:

    ```yaml
    topics: [climate, emissions, planning, heritage, development]
    file_topics:
      "https://example.gov.au/climate-act.pdf": [climate, emissions]
      "https://example.gov.au/heritage-act.pdf": [planning, heritage, development]
    ```

- `source_url` - Official webpage for the document
- `download_urls` - Array of direct download links
- `esg_metadata` - ESG/emissions metadata (see below)
- `spatial_metadata` - Geospatial metadata (see below)

### Step 2: Choose Your Document Type

GreenGovRAG automatically selects the appropriate plugin based on your metadata:

#### Federal Legislation

**Federal legislation:** link to `https://www.legislation.gov.au/<title ID>/latest/text/original/pdf`. Ingest looks up the version in force each time, including every volume. A dated link would keep serving the old law.

```yaml
- title: Environment Protection and Biodiversity Conservation Act 1999
  source_url: https://www.legislation.gov.au/Series/C2004A00485
  download_urls:
    - https://www.legislation.gov.au/C2004A00485/latest/text/original/pdf
  jurisdiction: federal
  category: legislation
  topic: biodiversity
  topics: [biodiversity, planning, water, heritage, vegetation, development]
  region: Australia
  sovereign: true
  spatial_metadata:
    spatial_scope: federal
    state: null
    lga_codes: []
    lga_names: []
    applies_to_all_lgas: true
    applies_to_point: false
```

#### Emissions Reporting

```yaml
- title: Clean Energy Regulator - Scope 1 Coal Mining Guideline
  source_url: https://cer.gov.au/
  download_urls:
    - https://cer.gov.au/document/estimating-emissions-and-energy-coal-mining-guideline
  jurisdiction: federal
  category: environment
  topic: emissions_reporting
  region: Australia
  sovereign: true
  esg_metadata:
    frameworks: [NGER, GHG_Protocol]
    measurement_standard: GHG_Protocol_Corporate_Standard
    emission_scopes: [scope_1]
    greenhouse_gases: [CO2, CH4, N2O]
    consolidation_method: operational_control
    methodology_type: calculation
    reportable_under_nger: true
    regulator: Clean Energy Regulator
    regulation_type: guideline
    activity_types: [fuel_combustion, fugitive_emissions]
    facility_types: [coal_mine]
    industry_codes: [B0600]  # ANZSIC code
  spatial_metadata:
    spatial_scope: federal
    applies_to_all_lgas: true
```

#### State Legislation

```yaml
- title: NSW Environmental Planning and Assessment Act 1979
  source_url: https://legislation.nsw.gov.au/view/html/inforce/current/act-1979-203
  download_urls:
    - https://legislation.nsw.gov.au/.../act-1979-203.pdf
  jurisdiction: state
  category: legislation
  topic: planning
  region: New South Wales
  sovereign: true
  spatial_metadata:
    spatial_scope: state
    state: NSW
    lga_codes: []
    lga_names: []
    applies_to_all_lgas: false  # State-specific
    applies_to_point: false
```

#### Local Government

```yaml
- title: City of Adelaide Development Plan
  source_url: https://www.cityofadelaide.com.au/planning-development/
  download_urls:
    - https://www.cityofadelaide.com.au/.../development-plan.pdf
  jurisdiction: local
  category: planning
  topic: development_control
  region: South Australia
  sovereign: true
  spatial_metadata:
    spatial_scope: local
    state: SA
    lga_codes: [40070]  # ABS LGA code
    lga_names: ["City of Adelaide"]
    applies_to_all_lgas: false
    applies_to_point: false
```

### Step 3: Add Your Configuration

1. **Edit the config file:**
   ```bash
   cd backend
   nano configs/documents_config.yml
   ```

2. **Add your entry** following the appropriate template above

3. **Save and validate** (see Step 4 below)

### Step 4: Validate Your Configuration

Run validation to ensure your config is correct:

```bash
cd backend
python -c "
from green_gov_rag.etl.loader import load_document_sources

sources = load_document_sources()
for source in sources:
    if 'Your Document Title' in source.config.get('title', ''):
        result = source.validate()
        if result.is_valid:
            print('✅ Valid configuration')
            print(f'Metadata: {source.get_metadata()}')
            print(f'URLs: {source.get_download_urls()}')
        else:
            print('❌ Validation failed')
            print(f'Errors: {result.errors}')
            print(f'Warnings: {result.warnings}')
"
```

### Step 5: Test Document Loading

Optional but recommended - test that the document can be ingested:

```bash
# Copy your entry into a small config file of its own, then download and process it
greengovrag-cli etl ingest --config configs/my_source.yml
greengovrag-cli etl parse
greengovrag-cli etl chunk
```

### Step 6: Submit Pull Request

Create a PR with:

- **Title:** `Add [Document Name] to document sources`
- **Description:** Brief explanation of the document and why it's relevant
- **Files changed:** `backend/configs/documents_config.yml`
- **Label:** `good first issue, documentation`

---

## Metadata Reference

### ESG Metadata Fields

For emissions and ESG-related documents:

```yaml
esg_metadata:
  # Frameworks
  frameworks: [NGER, GHG_Protocol, ISSB, TCFD, SASB]
  measurement_standard: GHG_Protocol_Corporate_Standard

  # Emission Classification
  emission_scopes: [scope_1, scope_2, scope_3]
  greenhouse_gases: [CO2, CH4, N2O, SF6, HFCs, PFCs, NF3]

  # Methodology
  consolidation_method: operational_control  # or equity_share, financial_control
  methodology_type: calculation  # or measurement, estimation

  # NGER-Specific
  reportable_under_nger: true
  scope_3_reportable: false
  nger_threshold_tonnes: 25000

  # Regulatory
  regulator: Clean Energy Regulator
  regulation_type: guideline  # or standard, requirement

  # Activity Classification
  activity_types: [fuel_combustion, fugitive_emissions, industrial_process]
  facility_types: [coal_mine, gas_facility, manufacturing]
  industry_codes: [B0600]  # ANZSIC codes
```

### Spatial Metadata Fields

For geospatially-filtered documents:

```yaml
spatial_metadata:
  # Scope
  spatial_scope: federal  # or state, local
  state: NSW  # NSW, VIC, QLD, SA, WA, TAS, NT, ACT (or null for federal)

  # LGA Filtering
  lga_codes: [40070, 40120]  # ABS LGA codes
  lga_names: ["City of Adelaide", "Adelaide Hills"]
  applies_to_all_lgas: false
  applies_to_point: false

  # Optional: Specific coordinates
  latitude: -34.9285
  longitude: 138.6007
  buffer_km: 50
```

---

## Plugin Auto-Selection

The factory automatically selects the correct plugin based on your metadata:

1. **Has `esg_metadata`** → `EmissionsReportingSource`
2. **`jurisdiction == 'local'`** → `LocalGovernmentSource`
3. **`jurisdiction == 'state'`** → `StateLegislationSource`
4. **`jurisdiction == 'federal'` + `category == 'legislation'`** → `FederalLegislationSource`
5. **Default** → `GenericDocumentSource`

---

## Troubleshooting

### Validation Errors

- **Error:** "Missing required field: title"
- **Fix:** Ensure all required fields are present: title, jurisdiction, category, topic

- **Error:** "Invalid download URL"
- **Fix:** URLs must start with `http://` or `https://`

### Import Errors

- **Error:** "ModuleNotFoundError: No module named 'aiohttp'"
- **Fix:** Install dependencies: `pip install -e .[dev]`

---

## Resources

### Documentation
- [Plugin Architecture](../developer-guide/architecture/plugin-system.md) - System design
- [Plugin API Reference](../reference/plugin-api.md) - Quick reference
- [Code Style Guide](code-style.md) - Coding standards
- [Testing Guide](testing.md) - How to write tests

### Code Examples
- `backend/green_gov_rag/etl/sources/base.py` - Base interfaces
- `backend/green_gov_rag/etl/sources/federal.py` - Federal legislation
- `backend/green_gov_rag/etl/sources/emissions.py` - Emissions reporting
- `backend/configs/documents_config.yml` - Configuration examples

### External Resources
- [Australian Legislation](https://www.legislation.gov.au/)
- [Clean Energy Regulator](https://cer.gov.au/)
- [ABS LGA Boundaries](https://www.abs.gov.au/statistics/standards/australian-statistical-geography-standard-asgs-edition-3/jul2021-jun2026/access-and-downloads/digital-boundary-files)
- [BeautifulSoup Documentation](https://www.crummy.com/software/BeautifulSoup/bs4/doc/)
- [aiohttp Documentation](https://docs.aiohttp.org/)

---

## Need Help?

- **Questions?** Open a [GitHub Discussion](https://github.com/sdp5/green-gov-rag/discussions)
- **Bug found?** Open a [GitHub Issue](https://github.com/sdp5/green-gov-rag/issues)
- **Quick questions?** Use the [Add Document Source template](https://github.com/sdp5/green-gov-rag/issues/new?template=add-document-source.md)

---

**Ready to contribute?** Pick an approach and submit your PR! 🚀
