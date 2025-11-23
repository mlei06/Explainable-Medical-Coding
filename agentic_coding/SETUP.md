# Inference-Only Setup Guide

## Quick Start

1. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```
   Or with `uv`:
   ```bash
   uv sync
   ```

2. **Start Qdrant:**
   ```bash
   docker run -d -p 6333:6333 -p 6334:6334 --name qdrant qdrant/qdrant
   ```

3. **Set API key:**
   ```bash
   export OPENAI_API_KEY="your-key-here"
   ```
   Or create `.env` file:
   ```bash
   echo "OPENAI_API_KEY=your-key-here" > .env
   ```

4. **Run inference:**
   ```bash
   python experiments/assign_codes.py --text "Patient presents with chest pain."
   ```

## Directory Structure

```
inference_only/
├── experiments/
│   ├── assign_codes.py      # Main inference script
│   ├── analyse_agent.py     # Step 1: Extract terms
│   ├── locate_agent.py      # Step 2: Locate codes
│   ├── verify_agent.py      # Step 3: Verify codes
│   ├── assign_agent.py      # Step 4: Assign final codes
│   ├── utils.py             # Utility functions
│   └── config.py            # Configuration
├── src/
│   ├── agents/              # Agent implementations
│   │   └── templates/      # Prompt templates (Jinja2)
│   ├── trie/                # ICD code trie data structure
│   │   └── connectors/     # CMS file downloader
│   ├── retrieval/           # Qdrant vector search
│   │   └── qdrant_search/  # Qdrant client and factory
│   └── finetune/
│       └── monitor.py       # Monitoring utilities
├── requirements.txt         # Python dependencies
├── pyproject.toml          # Project configuration (for uv)
└── README.md               # Full documentation
```

## What's Included

- ✅ All agent pipeline code (Analyse, Locate, Verify, Assign)
- ✅ ICD trie data structure and CMS downloader
- ✅ Qdrant vector search integration
- ✅ All prompt templates (Jinja2 YAML files)
- ✅ Core utilities and configuration

## What's Excluded

- ❌ Training/finetuning code
- ❌ Evaluation framework
- ❌ Dataset loaders (except minimal interface)
- ❌ Frontend code
- ❌ Testing code
- ❌ Development tools

## File Count

- Python files: ~34
- Template files: ~66 (Jinja2 YAML)
- Total files: ~106
- Size: ~776KB

