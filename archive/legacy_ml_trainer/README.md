# Legacy Classical ML Model Trainer & Model Lab Archive

This directory holds the archived legacy classical `.pkl` ML model trainer, Celery pipeline workers, and Model Lab surgery UI that were separated from the active Unleash-Agent application.

## What Was Archived Here
- `backend_api/lab_router.py` — `/lab/*` FastAPI router (`.pkl` upload, surgery analysis, CSV injection, execution, prediction)
- `backend_api/legacy_main_routes.py` — legacy routes extracted from `backend/api/main.py` (`/interpret`, `/auto-train`, `/train/manual`, `/jobs/{job_id}`, `/community-models`, `/jobs/{job_id}/feedback`, `/download_model`)
- `backend_pipelines/` — scikit-learn / `.pkl` training & refinement pipelines (`text_pipeline.py`, `image_pipeline.py`, `audio_pipeline.py`, `regression_pipeline.py`, `refine_pipeline.py`, `base.py`)
- `backend_workers/` — Celery background task app & pipeline runners (`celery_app.py`, `tasks.py`)
- `backend_core/` — legacy ML intent router (`router.py`), CSV validator (`data_validator.py`), and Pydantic trainer/lab schemas (`schemas.py`)
- `models_pkl/` — legacy trained `.pkl` artifacts moved out of `models/`
- `scripts/` — legacy trainer test/migration scripts (`migrate_db.py`, `quality_test.py`, `stress_test.py`, `test_api.py`, `test_model.py`, `test_render_live.py`)
- `frontend/legacy_trainer_sections.html` — `#classic-train-container`, `#lab-section`, and `#id-lab-btn` removed from `frontend/index.html`
- `frontend/legacy_trainer_logic.js` — legacy Classical Train + Model Lab JS handlers removed from `frontend/script_v2.js`

## Active Features Preserved in the Main App
- **Persona & Consciousness Forge** (`#train-section` / `#persona-forge-container`)
- **LLM Fine-Tuning Studio** (`#llm-section` / `backend/api/llm_studio_router.py` & QLoRA bundles)
- **Synthetic Dataset Studio** (`#synth-section` / `backend/core/synthetic_studio.py`)
- **Local Chat Arena, Autonomous Coding Agent, Skills & Traces**
