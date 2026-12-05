# Archived from backend/api/main.py: Classical ML Trainer & Job Routes

from fastapi import Depends, HTTPException, UploadFile, File, Form, BackgroundTasks
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from typing import List
from uuid import uuid4
import os
import shutil

from backend.core.schemas import TrainingRequest, JobResponse, JobStatusResponse, FeedbackRequest
from backend.core.router import interpret_intent
from backend.db.database import get_db
from backend.db.models import Job


def register_legacy_ml_routes(app):
    """Registers legacy classical ML /auto-train, /train/manual, /interpret, and /jobs routes."""

    def _use_local_background_fallback() -> bool:
        return True

    @app.post("/interpret")
    def interpret(req: TrainingRequest):
        intent = interpret_intent(req.task)
        return intent

    @app.post("/auto-train", response_model=JobResponse)
    def auto_train(req: TrainingRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
        intent = interpret_intent(req.task)
        intent_payload = intent.model_dump()
        intent_payload["user_prompt"] = req.task
        job = Job(intent=intent_payload, username=req.username)
        db.add(job)
        db.commit()
        db.refresh(job)
        if _use_local_background_fallback():
            from backend.workers.tasks import run_auto_train_pipeline
            background_tasks.add_task(run_auto_train_pipeline.run, job.id)
        else:
            from backend.workers.tasks import run_auto_train_pipeline
            run_auto_train_pipeline.delay(job.id)
        return JobResponse(job_id=job.id, status=job.status, message="Job queued successfully")

    @app.post("/train/manual", response_model=JobResponse)
    async def train_manual(
        background_tasks: BackgroundTasks,
        task: str = Form(...),
        username: str = Form("Anonymous"),
        files: List[UploadFile] = File(...),
        db: Session = Depends(get_db)
    ):
        intent = interpret_intent(task)
        intent_payload = intent.model_dump()
        intent_payload["user_prompt"] = task
        os.makedirs("uploads", exist_ok=True)
        dfs = []
        import pandas as pd
        for file in files:
            temp_path = os.path.join("uploads", f"part_{uuid4().hex}_{file.filename}")
            with open(temp_path, "wb") as buffer:
                shutil.copyfileobj(file.file, buffer)
            try:
                dfs.append(pd.read_csv(temp_path))
            except Exception:
                continue

        if not dfs:
            raise HTTPException(status_code=400, detail="No valid CSV files uploaded")
        merged_df = pd.concat(dfs, ignore_index=True)
        final_path = os.path.join("uploads", f"manual_merged_{uuid4().hex}.csv")
        merged_df.to_csv(final_path, index=False)
        job = Job(intent=intent_payload, username=username)
        db.add(job)
        db.commit()
        db.refresh(job)
        if _use_local_background_fallback():
            from backend.workers.tasks import run_manual_train_pipeline
            background_tasks.add_task(run_manual_train_pipeline.run, job.id, final_path)
        else:
            from backend.workers.tasks import run_manual_train_pipeline
            run_manual_train_pipeline.delay(job.id, final_path)
        return JobResponse(job_id=job.id, status=job.status, message="Manual training queued")

    @app.get("/jobs/{job_id}", response_model=JobStatusResponse)
    def get_job_status(job_id: str, db: Session = Depends(get_db)):
        job = db.query(Job).filter(Job.id == job_id).first()
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return JobStatusResponse(
            job_id=job.id,
            status=job.status,
            intent=job.intent,
            model_path=job.model_path,
            message=job.message,
        )

    @app.get("/community-models")
    def get_community_models(db: Session = Depends(get_db)):
        jobs = db.query(Job).filter(Job.status == "completed").order_by(Job.id.desc()).limit(10).all()
        result = []
        for j in jobs:
            task_type = j.intent.get("task", "Unknown Task") if j.intent else "Unknown Task"
            modality = j.intent.get("modality", "text") if j.intent else "text"
            acc = j.accuracy.get("accuracy", 0.0) if j.accuracy and isinstance(j.accuracy, dict) else 0.0
            rating = j.feedback.get("rating") if j.feedback and isinstance(j.feedback, dict) else None
            result.append({
                "job_id": j.id,
                "username": j.username or "Anonymous",
                "task_type": task_type,
                "modality": modality,
                "accuracy": acc,
                "rating": rating,
            })
        return result

    @app.post("/jobs/{job_id}/feedback")
    def submit_feedback(job_id: str, req: FeedbackRequest, db: Session = Depends(get_db)):
        job = db.query(Job).filter(Job.id == job_id).first()
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        job.feedback = {"rating": req.rating, "comment": req.comment}
        db.commit()
        return {"status": "success", "message": "Feedback saved"}

    @app.get("/download_model")
    def download_model(job_id: str = None, db: Session = Depends(get_db)):
        if job_id:
            job = db.query(Job).filter(Job.id == job_id).first()
            if job and job.model_path and os.path.exists(job.model_path):
                return FileResponse(job.model_path, filename=os.path.basename(job.model_path))
        model_path = os.path.join("models", "model.pkl")
        if os.path.exists(model_path):
            return FileResponse(model_path, filename="model.pkl")
        raise HTTPException(status_code=404, detail="No trained models found")
