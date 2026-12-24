#!/bin/sh
# The whole document pipeline, run by the ETL job on AWS and on Azure.
#
# A stage still runs if an earlier one failed for some documents, so that one bad
# document doesn't stop the others. The job then fails at the end.
#
# Needs the ETL image (INSTALL_ETL=true).

: "${VECTOR_STORE_TYPE:?must be set, or the API may search a different store}"

if ! python -c "import unstructured.partition.pdf"; then
    echo "The PDF parsers are missing. Run this in the ETL image (INSTALL_ETL=true)." >&2
    exit 1
fi

failed=0
run() {
    echo "=== $* ==="
    "$@" || failed=1
}

run greengovrag-cli etl ingest --config /app/configs/documents_config.yml
run greengovrag-cli etl parse
run greengovrag-cli etl chunk --chunk-size 500 --chunk-overlap 100
run greengovrag-cli db load-chunks
run greengovrag-cli rag index --vector-store "$VECTOR_STORE_TYPE" --collection greengovrag

exit "$failed"
