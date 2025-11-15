# Demo UI Bridge

The `demo-ui/` folder contains a lightweight FastAPI service plus a static front-end
for experimenting with the Explainable Coding workflow. It proxies every API call
to the main `api.py` process, so you can iterate on UI changes without reloading
models or exposing local paths to the browser.

## Modes & Capabilities

### Predict mode
- Upload your own note or pick any of the shipped samples from `data/sample-notes/` via the in-app dropdown, then optionally run the built-in **De-identify** action
  to strip PHI in-place (uses the upstream `/deidentify` endpoint).
- Choose between local PLM models and the OpenAI LLM path, including ICD-9/10 switching.
- Review AI-suggested ICD/CPT codes with reasoning, probabilities, evidence spans,
  and highlighted tokens. Toggle between ICD/CPT displays after prediction.
- Add or remove suggested codes, search the reference dictionaries, or enter custom codes.
- Finalize selections and export them to timestamped folders under `demo-ui/output/`.

### Review mode
- Browse previously exported admissions, search by folder/admission ID, and reload
  the saved note plus finalized codes.
- Edit descriptions, add/remove codes, update admission IDs, and re-export.
- View evidence spans from the saved JSON with synchronized highlighting in the note.

## Running the bridge locally

1. **Start the upstream API** (loads models, exposes `/predict-explain`, `/deidentify`, etc.).
   By default the bridge expects it on `http://localhost:8084`. Override with
   `UPSTREAM_API_BASE=http://host:port`.

2. **Install bridge requirements** (from the repo root):
   ```bash
   pip install -r demo-ui/requirements.txt
   ```

3. **Launch the bridge server**:
   ```bash
   cd demo-ui
   uvicorn main:app --reload --port 8090
   ```
   The `--reload` flag is optional but handy while editing front-end files.

4. **Open the UI** at [http://localhost:8090](http://localhost:8090).
   Static assets are served from `demo-ui/frontend/` at `/ui/*`. All API calls
   are proxied server-side to avoid CORS headaches.

## Proxied endpoints

The bridge exposes a stable set of routes that simply forward to the upstream API:

| Route                            | Upstream target            | Purpose                                   |
|----------------------------------|----------------------------|-------------------------------------------|
| `GET /models`                    | `/models`                  | Fetch available PLM model paths          |
| `GET /explain-methods`           | `/explain-methods`         | Populate explainability options          |
| `POST /predict-explain`          | `/predict-explain`         | Local (PLM) inference                     |
| `POST /predict-explain-llm`      | `/predict-explain-llm`     | LLM inference                             |
| `POST /deidentify`               | `/deidentify`              | De-identify note text (used by UI button) |
| `GET /description.json`          | `/description.json`        | Fetch model metadata if available         |

Additional routes are handled locally:

- `GET /code-search?system=icd9&q=...` — searches bundled code description JSONs.
- `GET /sample-notes` and `GET /sample-notes/{id}` — power the sample-note dropdown by reading files in `data/sample-notes/`.
- `POST /submit-codes` — saves finalized codes/notes into `demo-ui/output/`.
- `GET /output-folders` & related helpers — enumerate existing exports for review mode.
