# Stixify

[![codecov](https://codecov.io/gh/muchdogesec/stixify/graph/badge.svg?token=RGT4J6UILE)](https://codecov.io/gh/muchdogesec/stixify)

## Before you begin...

We offer a fully hosted web version of Stixify which includes many additional features over those in this codebase. [You can find out more about the web version here](https://www.stixify.com/).

- [Convert a PDF to STIX 2.1](https://www.stixify.com/guides/pdf-to-stix/)
- [Verify extracted objects against report evidence](https://www.stixify.com/guides/verify-report-evidence/)

## Overview

![](docs/stixify.png)

Stixify takes a file and converts into structured threat intelligence.

Lots of intelligence is shared in PDFs, Word docs, Powerpoints, emails, Slack messages, etc.

To help automate the extraction of intelligence from these documents, Stixify automatically extracts indicators for viewing to a user.

It works at a high level like so:

1. A file is added to Stixify (selecting profile to be used)
2. The file is converted into markdown by file2txt
3. The markdown is run through txt2stix where txt2stix pattern extractions/whitelists/aliases are run based on staff defined profile
4. STIX bundles are generated for the file, and stored in a database called `stixify` and a collection matching the `identity` ID used to create the objects
5. A user can access the bundle data or specific objects in the bundle via the API

## tl;dr

[![Stixify](https://img.youtube.com/vi/etK5NhrsHtU/0.jpg)](https://www.youtube.com/watch?v=etK5NhrsHtU)

[Watch the demo](https://www.youtube.com/watch?v=etK5NhrsHtU).

## Install

### Download and configure

```shell
# clone the latest code
git clone https://github.com/muchdogesec/stixify
```

### Pre-requisites

**IMPORTANT**: ArangoDB and Postgres must be running. These are not deployed in the compose file.

### Configuration options

Stixify has various settings that are defined in an `.env` file.

To create a template for the file:

```shell
cp .env.example .env
```

To see more information about how to set the variables, and what they do, read the `.env.markdown` file.

### Build the Docker Image

```shell
sudo docker compose build
```

### Start the server

```shell
sudo docker compose up
```

### Generate the cluster

Obstracts can be used to cluster posts together around topics. To do this, you must build the embeddings;

```shell
python manage.py build_embeddings
```

Now use the API and run `POST v1/topics/build_clusters` with `force` = `false` to generate your first clusters. You will need indexed report and the `CLASSIFIER_*` env files must configured in a way that match the number of posts and the types of topics being discussed in them (e.g. if you have a high min cluster size, but wide range of topics, few clusters might end up being created).

### Review incident evidence

Use the staff-reviewed pair manifest to prepare a separate review of the stored
report titles and summaries. The export keeps the original pair indices and
omits the expected outcomes. Use the pair index to join reviewer decisions back
to the manifest after review.

```shell
python manage.py build_clusters --preview --evaluation-file reviewed-pairs.json --review-evidence
```

The command reads up to 50 pairs, requires both reports to be CLEAR or GREEN,
and bounds each summary excerpt to 1,200 characters. A truncated excerpt carries
a flag. The export skips any pair labeled for restricted-input checks and runs
without clustering or provider calls. Compare the affected entity and the
specific event against each report. Check dates where available and record
uncertain evidence separately from conflicting evidence.

### Access the server

The webserver (Django) should now be running on: http://127.0.0.1:8004/

You can access the Swagger UI for the API in a browser at: http://127.0.0.1:8004/api/schema/swagger-ui/

## Reconcile CVEs

When Vulmatch confirms a CVE is missing, Stixify stores a report-scoped
STIX Vulnerability marked `x_txt2stix_provisional`. The daily Celery Beat job
retries pending lookups, imports the canonical Vulnerability when available,
and updates the report, its relationships, and its search index.

Check existing reports for missing CVE objects with a dry run.

```bash
python manage.py reconcile_cves --dry-run
```

Use `--report-id <uuid>` to scope a pilot to one report. Run the command
without `--dry-run` to apply repairs using saved extractions.

## Contributing notes

Stixify is made up of different core external components that support most of its functionality.

At a high-level the Stixify pipeline looks like this: https://miro.com/app/board/uXjVKxw0HPw=/

Generally if you want to improve how Stixify performs functionality, you should address the changes in;

* [file2txt](https://github.com/muchdogesec/file2txt/): converts the file into a markdown file (which is used to extract data from)
* [txt2stix](https://github.com/muchdogesec/txt2stix): turns the markdown file into STIX objects
* [stix2arango](https://github.com/muchdogesec/stix2arango): manages the logic to insert the STIX objects into the database

For anything else, then the Obstracts codebase is where you need to be :)

## License

[Apache 2.0](/LICENSE).
