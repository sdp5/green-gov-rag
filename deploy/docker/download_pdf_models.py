"""Download the models used to parse PDFs, while building the ETL image.

An ETL container is new for each run, so it would otherwise fetch them every time.
"""

from unstructured.nlp.tokenize import pos_tag, sent_tokenize
from unstructured_inference.models import tables
from unstructured_inference.models.base import get_model

get_model()  # page layout
tables.load_agent()  # table structure
pos_tag(sent_tokenize("Downloads the language data on first use.")[0])
