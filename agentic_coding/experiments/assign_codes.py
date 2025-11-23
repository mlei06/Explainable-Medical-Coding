#!/usr/bin/env python3
"""Script to assign ICD codes to medical text using the same pipeline as benchmark.py.

This script takes text as input and outputs the assigned codes without any evaluation framework.

Usage:
    # Set up API key (choose one method):
    # 1. Create a .env file in the project root with: OPENAI_API_KEY=your-key
    # 2. Or export: export OPENAI_API_KEY="your-key"
    
    # Run with default example text (if no text provided):
    python assign_codes.py

    # From command line argument (OpenAI - default):
    python assign_codes.py --text "Patient presents with chest pain and shortness of breath."

    # Using GPT-3.5 (cheaper):
    python assign_codes.py --text "..." --model-deployment "gpt-3.5-turbo"

    # Using Azure OpenAI instead:
    python assign_codes.py --text "..." --provider azure --model-deployment "o4-mini-1"

    # From stdin:
    echo "Patient presents with..." | python assign_codes.py
"""

import argparse
import os
import sys
import typing as typ
from pathlib import Path

from dotenv import load_dotenv

import datasets
import pydantic
import rich

from agents.analyse_agent import create_analyse_agent
from agents.assign_agent import create_assign_agent
from agents.locate_agent import create_locate_agent
from agents.verify_agent import create_verify_agent
import utils as exp_utils
from retrieval.qdrant_search import models as qdrant_models
from retrieval.qdrant_search import client as qdrant_client
from retrieval.qdrant_search import factory as qdrant_factory

import analyse_agent as step1
import locate_agent as step2
import verify_agent as step3
import assign_agent as step4


class Arguments(pydantic.BaseModel):
    """Args for the script."""

    text: str = ""  # Input text (can be provided via stdin or argument)

    base_model: dict[str, typ.Any] = {
        "provider": "openai",
        "deployment": "gpt-5",
        "api_base": "https://api.openai.com/v1",
        "endpoint": "chat/completions",
        "use_cache": True,
    }
    temperature: float = 0.6
    max_tokens: int = 50_000

    analyse_agent: dict[str, typ.Any] = {
        "agent_type": "base",
        "prompt_name": "analyse_agent/base_v2",
    }
    locate_agent: dict[str, typ.Any] = {
        "agent_type": "split",
        "prompt_name": "locate_agent/locate_few_terms_v1",
    }
    verify_agent: dict[str, typ.Any] = {
        "agent_type": "reasoning",
        "prompt_name": "verify_agent/few_per_term_v2",
    }
    assign_agent: dict[str, typ.Any] = {
        "agent_type": "reasoning",
        "prompt_name": "assign_agent/reasoning_v7",
    }

    batch_size: int = 1
    num_workers: int = 1
    all_codes: bool = True  # whether to use all codes in ICD (True for inference without targets)

    topk_assignable_terms: int = 10
    embed_config: list[dict[str, str]] = [
        {
            "type": "st",
            "model_name": "pritamdeka/S-PubMedBert-MS-MARCO",
            "query_key": "output",
        },
    ]

    qdrant_config: qdrant_models.FactoryConfig = qdrant_models.FactoryConfig()
    distance: str = "Cosine"
    hnsw: dict[str, int] = {"m": 32, "ef_construct": 256}

    use_cache: bool = True  # whether to cache on request level


def decode_with_fallback(row: dict[str, typ.Any]) -> dict[str, typ.Any]:
    """Decode locate agent output with fallback."""
    decoded_output = [
        [
            row["terms"][idx][term_idx - 1]["id"]
            for term_idx in group
            if len(row["terms"][idx]) >= term_idx > 0
        ]
        for idx, group in enumerate(row["output"])
    ]
    # Fallback: if all groups are empty, use all available terms for this sample
    if not any(decoded_output):
        # fallback: use all term ids from x["terms"]
        fallback = [[term["id"] for term in group] for group in row["terms"]]
        return {**row, "output": fallback}
    return {**row, "output": decoded_output}


def decode_predictions(row: dict[str, typ.Any]) -> dict[str, typ.Any]:
    """Decode the predictions from the verify agent output."""
    merged_codes = {}
    for idx, group in enumerate(row["output"]):
        for code_idx in group:
            if 0 < code_idx <= len(row["codes"][idx]):
                code_entry = row["codes"][idx][code_idx - 1]
                code = code_entry["code"]

                if code not in merged_codes:
                    merged_codes[code] = {
                        "code": code,
                        "description": code_entry["description"],
                        "id": code_entry["id"],
                        "paths": [code_entry["path"]],
                    }
                else:
                    merged_codes[code]["paths"].append(code_entry["path"])

    # If no codes were merged, return original codes
    if not merged_codes:
        for idx, group in enumerate(row["codes"]):
            for code_entry in group:
                if code_entry["code"] not in merged_codes:
                    merged_codes[code_entry["code"]] = {
                        "code": code_entry["code"],
                        "description": code_entry["description"],
                        "id": code_entry["id"],
                        "paths": [code_entry["path"]],
                    }
                else:
                    merged_codes[code_entry["code"]]["paths"].append(code_entry["path"])

    # Build output dictionary and merged list
    merged_codes_list = []
    for code, data in merged_codes.items():
        merged_entry = {
            "code": code,
            "description": data["description"],
            "id": data["id"],
            "path": ", ".join(sorted(data["paths"])),
        }
        merged_codes_list.append(merged_entry)

    return {
        **row,
        "output": list(merged_codes.keys()),
        "codes": merged_codes_list,
    }


def run(args: Arguments):
    """Run the coding pipeline on input text."""
    # Build ICD trie
    rich.print("[blue]Building ICD trie...[/blue]")
    xml_trie = exp_utils.build_icd_trie(year=2022)
    
    # Debug: Check trie contents
    total_terms = len(xml_trie.index)
    assignable_terms = len([t for t in xml_trie.index.values() if t.assignable])
    rich.print(f"[cyan]Trie stats: {total_terms} total terms, {assignable_terms} assignable terms[/cyan]")

    # Initialize Qdrant service
    qdrant_service = qdrant_client.QdrantSearchService(
        **args.qdrant_config.model_dump()
    )

    # Create a minimal dataset from input text
    input_dataset = datasets.Dataset.from_dict(
        {
            "note": [args.text],
            "targets": [[]],  # Empty targets since we're not evaluating
            "note_type": ["unknown"],
            "aid": ["input"],
        }
    )

    ###### 1. Analyze Agent ######
    rich.print("[blue]Step 1: Running Analyse Agent...[/blue]")
    analyse_agent = create_analyse_agent(
        **args.analyse_agent,
        sampling_params={
            "temperature": args.temperature,
            "max_completion_tokens": args.max_tokens,
            "seed": 1,
            "model": args.base_model["deployment"],
            "reasoning_effort": "low",
        },
    )

    task_maker = analyse_agent(
        init_client_fn=exp_utils._init_client_fn(**args.base_model),
        seed=1,
    )

    analyse_data = step1.pipe(
        agent=task_maker,
        embed_config=args.embed_config,
        trie=xml_trie,
        dataset=input_dataset,
        qdrant_service=qdrant_service,
        rank=args.topk_assignable_terms,
        num_workers=args.num_workers,
        batch_size=args.batch_size,
        seed=1,
        hnsw=args.hnsw,
        distance=args.distance,
        all_codes=args.all_codes,
    )

    ###### 2. Locate Agent ######
    rich.print("[blue]Step 2: Running Locate Agent...[/blue]")
    locate_agent = create_locate_agent(
        **args.locate_agent,
        sampling_params={
            "temperature": args.temperature,
            "max_completion_tokens": args.max_tokens,
            "seed": 1,
            "model": args.base_model["deployment"],
            "reasoning_effort": "low",
        },
    )

    task_maker = locate_agent(
        init_client_fn=exp_utils._init_client_fn(**args.base_model),
        seed=1,
    )

    locate_data = step2.pipe(
        agent=task_maker,
        trie=xml_trie,
        dataset=analyse_data,
        num_workers=args.num_workers,
        batch_size=args.batch_size,
        seed=1,
    )

    ###### 3. Verify Agent ######
    rich.print("[blue]Step 3: Running Verify Agent...[/blue]")
    verify_agent = create_verify_agent(
        **args.verify_agent,
        sampling_params={
            "temperature": args.temperature,
            "max_completion_tokens": args.max_tokens,
            "seed": 1,
            "model": args.base_model["deployment"],
            "reasoning_effort": "low",
        },
    )
    task_maker = verify_agent(
        init_client_fn=exp_utils._init_client_fn(**args.base_model),
        seed=1,
    )
    verify_data = step3.pipe(
        agent=task_maker,
        dataset=locate_data,
        trie=xml_trie,
        num_workers=args.num_workers,
        batch_size=args.batch_size,
        seed=1,
    )

    ###### 4. Assign Agent ######
    rich.print("[blue]Step 4: Running Assign Agent...[/blue]")
    assign_agent = create_assign_agent(
        **args.assign_agent,
        sampling_params={
            "temperature": args.temperature,
            "max_completion_tokens": args.max_tokens,
            "seed": 1,
            "model": args.base_model["deployment"],
            "reasoning_effort": "low",
        },
    )
    task_maker = assign_agent(
        init_client_fn=exp_utils._init_client_fn(**args.base_model),
    )
    assign_data = step4.pipe(
        agent=task_maker,
        dataset=verify_data,
        trie=xml_trie,
        num_workers=args.num_workers,
        batch_size=args.batch_size,
        seed=1,
    )

    # Extract and return the assigned codes
    if len(assign_data) == 0:
        return []
    assigned_codes = assign_data["output"][0] if assign_data["output"] else []
    return assigned_codes


def main():
    """Main entry point."""
    # Load environment variables from .env file if it exists
    env_path = Path(__file__).parent.parent / ".env"
    if env_path.exists():
        load_dotenv(env_path)
    else:
        # Also try loading from current directory
        load_dotenv()
    
    parser = argparse.ArgumentParser(
        description="Assign ICD codes to medical text using the coding pipeline"
    )
    parser.add_argument(
        "--text",
        type=str,
        default="",
        help="Input medical text (if not provided, reads from stdin)",
    )
    parser.add_argument(
        "--model-deployment",
        type=str,
        default="gpt-4",
        help="Model deployment name (e.g., 'gpt-4', 'gpt-3.5-turbo' for OpenAI, 'o4-mini-1' for Azure)",
    )
    parser.add_argument(
        "--provider",
        type=str,
        default="openai",
        choices=["azure", "openai", "vllm", "mistral"],
        help="LLM provider (default: openai)",
    )
    parser.add_argument(
        "--api-base",
        type=str,
        default="https://api.openai.com/v1",
        help="API base URL (defaults to https://api.openai.com/v1 for OpenAI)",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=0.6,
        help="Temperature for sampling",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=50_000,
        help="Maximum tokens for completion",
    )

    args = parser.parse_args()

    # Check for API key environment variable
    if args.provider == "openai" and not os.environ.get("OPENAI_API_KEY"):
        rich.print("[yellow]Warning: OPENAI_API_KEY environment variable not set[/yellow]")
        rich.print("[yellow]Set it with: export OPENAI_API_KEY='your-key-here'[/yellow]")
    elif args.provider == "azure" and not os.environ.get("AZURE_OPENAI_API_KEY"):
        rich.print("[yellow]Warning: AZURE_OPENAI_API_KEY environment variable not set[/yellow]")
        rich.print("[yellow]Set it with: export AZURE_OPENAI_API_KEY='your-key-here'[/yellow]")
    
    # Read text from stdin if not provided, or use default example
    text = args.text
    if not text:
        # Try reading from stdin (non-blocking check)
        if sys.stdin.isatty():
            # No stdin input, use default example
            default_text = (
                "Patient is a 45-year-old male presenting with acute chest pain, "
                "shortness of breath, and diaphoresis. History of hypertension and diabetes. "
                "ECG shows ST elevation in leads II, III, and aVF. Troponin levels elevated. "
                "Diagnosis: Acute ST-elevation myocardial infarction."
            )
            rich.print("[yellow]No text provided. Using default example text:[/yellow]")
            rich.print(f"[cyan]{default_text}[/cyan]\n")
            text = default_text
        else:
            # Reading from stdin
            rich.print("[yellow]Reading text from stdin...[/yellow]")
            text = sys.stdin.read().strip()
            if not text:
                rich.print("[red]Error: No text provided[/red]")
                sys.exit(1)

    # Create arguments object
    # For OpenAI, use default API base; for Azure, use provided or default
    api_base = args.api_base
    if args.provider == "openai" and api_base == "https://api.openai.com/v1":
        # Already set correctly
        pass
    elif args.provider == "openai":
        api_base = "https://api.openai.com/v1"
    
    base_model_config = {
        "provider": args.provider,
        "deployment": args.model_deployment,
        "api_base": api_base,
        "endpoint": "chat/completions",
        "use_cache": True,
    }
    
    # Add api_version only for Azure
    if args.provider == "azure":
        base_model_config["api_version"] = "2025-04-01-preview"
    
    script_args = Arguments(
        text=text,
        base_model=base_model_config,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
    )

    # Run the pipeline
    try:
        assigned_codes = run(script_args)
        rich.print("\n[green]Assigned Codes:[/green]")
        if assigned_codes:
            for code in assigned_codes:
                rich.print(f"  - {code}")
        else:
            rich.print("  [yellow]No codes assigned[/yellow]")
    except Exception as e:
        rich.print(f"[red]Error: {e}[/red]")
        import traceback

        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()

