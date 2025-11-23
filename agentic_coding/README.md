# CodeSeeker Inference-Only

This is a minimal inference-only version of CodeSeeker that includes only the files necessary to run `assign_codes.py` for assigning ICD codes to medical text.

## Setup

### Prerequisites

- Python 3.12
- Docker (for Qdrant vector database)

### Installation

1. **Install dependencies:**

   Using `pip`:
   ```bash
   pip install -r requirements.txt
   ```

   Or using `uv` (recommended):
   ```bash
   uv sync
   ```

2. **Set up Qdrant (vector database):**

   Start Qdrant in a Docker container:
   ```bash
   docker run -d -p 6333:6333 -p 6334:6334 --name qdrant qdrant/qdrant
   ```

   Verify it's running:
   ```bash
   docker ps | grep qdrant
   ```

3. **Set up API keys:**

   Create a `.env` file in the project root:
   ```bash
   echo "OPENAI_API_KEY=your-key-here" > .env
   ```

   Or export as environment variable:
   ```bash
   export OPENAI_API_KEY="your-key-here"
   ```

   For Azure OpenAI:
   ```bash
   export AZURE_OPENAI_API_KEY="your-key-here"
   ```

## Usage

### Basic Usage

Run with default example text:
```bash
python experiments/assign_codes.py
```

### With Custom Text

From command line:
```bash
python experiments/assign_codes.py --text "Patient presents with chest pain and shortness of breath."
```


### Command-Line Options

- `--text`: Input medical text (if not provided, reads from stdin or uses default example)
- `--model-deployment`: Model name (e.g., "gpt-4", "gpt-3.5-turbo" for OpenAI)
- `--temperature`: Temperature for sampling (default: 0.6)
- `--max-tokens`: Maximum tokens for completion (default: 50000)

## How It Works

The script uses a 4-step agent pipeline:

1. **Analyse Agent**: Extracts medical terms from input text and searches for related ICD codes
2. **Locate Agent**: Identifies which specific ICD terms are present in the text
3. **Verify Agent**: Verifies that the located codes are correct for the given text
4. **Assign Agent**: Assigns the final ICD code(s) using ICD coding guidelines

## First Run

On the first run, the script will:
- Download ICD-10 code files from CMS (if not already cached)
- Build the ICD trie data structure
- Create Qdrant vector indices for code search

This may take several minutes. Subsequent runs will be faster as the data is cached.

## Troubleshooting

### Qdrant Connection Error

If you see `Connection refused` errors, make sure Qdrant is running:
```bash
docker ps | grep qdrant
```

If not running, start it:
```bash
docker run -d -p 6333:6333 -p 6334:6334 --name qdrant qdrant/qdrant
```

### Missing API Key

Make sure your API key is set:
```bash
echo $OPENAI_API_KEY  # Should print your key
```

### Module Not Found Errors

Make sure all dependencies are installed:
```bash
pip install -r requirements.txt
```

## Files Included

- `experiments/assign_codes.py` - Main inference script
- `experiments/utils.py` - Utility functions
- `experiments/config.py` - Configuration
- `experiments/*_agent.py` - Agent pipeline steps
- `src/agents/` - Agent implementations
- `src/agents/templates/` - Prompt templates
- `src/trie/` - ICD code trie data structure
- `src/retrieval/` - Qdrant vector search integration
- `src/finetune/monitor.py` - Monitoring utilities (used by utils)

## Notes

- This is an inference-only version. Training, evaluation, and fine-tuning dependencies are excluded.
- ICD files are downloaded and cached automatically on first run.
- The script requires internet access for:
  - Downloading ICD files from CMS
  - API calls to LLM providers
  - Downloading embedding models (first run only)

