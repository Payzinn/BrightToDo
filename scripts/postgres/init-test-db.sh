#!/bin/sh
set -eu

createdb --username "$POSTGRES_USER" --maintenance-db "$POSTGRES_DB" "$POSTGRES_TEST_DB"
