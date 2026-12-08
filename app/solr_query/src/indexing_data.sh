#!/usr/bin/env bash

# This script is used to index the sample data into the Solr core
#
# Uses the SOLR_FULL_TEXT_RW_USERNAME/PASSWORD/URL env vars

# Example: ./indexing_data.sh core-x
sample_data_directory="$1" #Directory where the sample data is located (XML files)

for file in "$sample_data_directory/"*.xml
    do
        echo "Indexing $file 🌞!!!"
        curl -u $SOLR_FULL_TEXT_RW_USERNAME:"$SOLR_FULL_TEXT_RW_PASSWORD" "$SOLR_FULL_TEXT_RW_URL/update?commit=true" -H "Content-Type: text/xml" --data-binary @"$file"
    done
