# Minimal dataloader module for inference-only use
# These imports are only needed for the run() functions in agent files,
# which are not used by assign_codes.py

from dataloader.interface import load_dataset  # noqa: F401

# Empty DATASET_CONFIGS dict - not needed for inference
DATASET_CONFIGS: dict[str, dict] = {}

