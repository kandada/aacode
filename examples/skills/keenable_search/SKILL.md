## Description
Search the web with the Keenable API. Returns the title, URL and snippet of each result. Optional example; needs KEENABLE_API_KEY.

## Parameters
- query: search query
- max_results: number of results to return, 1 to 50 (default 10)

## Example
run_skills("keenable_search", {"query": "python asyncio tutorial", "max_results": 5})

## Remote Endpoint
https://api.keenable.ai/v1/search

## Secret
Read from the KEENABLE_API_KEY environment variable. Do not write the key in this file.

## Setup
This example is off by default. Copy this folder to `skills/keenable_search` and set KEENABLE_API_KEY.
