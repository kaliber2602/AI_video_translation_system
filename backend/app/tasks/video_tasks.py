# app/tasks/video_tasks.py - Standardized Celery Tasks (No SQLAlchemy)

import os

import logging

import uuid

from pathlib import Path

from app.core.config import OUTPUT_DIR, UPLOAD_DIR

from datetime import datetime, timezone

from typing import Optional, Dict, Any, List

import torch

try:

    from celery import Task

except ImportError:

    class Task:

        pass



from app.tasks.celery_app import celery_app

from app.models import Video, VideoPipelineConfig, PipelineJob

from app.models.enums import JobStatus

from app.services.job_service import JobService

from app.pipeline.orchestrator import run_full_pipeline

from app.core.database import DatabaseSession, desc



logger = logging.getLogger("app.tasks.video_tasks")



# Auto-detect and log device for Celery worker

cuda_available = torch.cuda.is_available()

if cuda_available:

    logger.info("Celery Worker: CUDA detected - using GPU (%s, Memory: %.1fGB)",

                torch.cuda.get_device_name(0),

                torch.cuda.get_device_properties(0).total_memory / 1e9)

else:

    logger.info("Celery Worker: CUDA not detected - using CPU")





def resolve_video_input_path(video, upload_dir) -> Optional[str]:

    """Resolve video path on local disk, or auto-download from Object Storage (MinIO/S3)."""

    if video.original_path and os.path.exists(video.original_path):

        return video.original_path

    for file in sorted(upload_dir.glob(f"{video.id}_*"), key=lambda f: f.stat().st_size, reverse=True):

        if file.suffix.lower() in [".mp4", ".mov", ".avi", ".mkv", ".webm"] and file.stat().st_size > 1024:

            return str(file)

    # Download from Object Storage fallback (multi-node architecture)

    try:

        from app.services.s3_service import storage_manager

        ext = Path(video.original_filename or "video.mp4").suffix or ".mp4"

        candidates = [

            f"videos/{video.id}/original{ext}",

            f"videos/{video.id}/original.mp4",

            f"uploads/{video.id}_{video.original_filename or 'video.mp4'}",

            f"{video.id}_{video.original_filename or 'video.mp4'}",

        ]

        target_path = upload_dir / f"{video.id}_{video.original_filename or 'video.mp4'}"

        upload_dir.mkdir(parents=True, exist_ok=True)

        for s3_key in candidates:

            if storage_manager.download_file(s3_key, str(target_path)):

                logger.info(f"Successfully downloaded video #{video.id} from Object Storage ({s3_key}) -> {target_path}")

                return str(target_path)

    except Exception as e:

        logger.warning(f"Could not download video #{video.id} from storage: {e}")

    return None



def resolve_tts_audio_path(video_id: int, language: str = "vi", fallback_path: Optional[str] = None) -> Optional[str]:

    """Resolve TTS audio path on local disk, or auto-download from Object Storage (MinIO/S3)."""

    lang_clean = (language or "vi").lower().strip().split("-")[0].split("_")[0]

    tts_dir = OUTPUT_DIR / f"tts_{video_id}"

    candidates_local = [

        tts_dir / f"tts_{language}.wav",

        tts_dir / f"tts_{lang_clean}.wav",

    ]

    if fallback_path:

        candidates_local.insert(0, Path(fallback_path))



    for p in candidates_local:

        if p and p.exists() and p.stat().st_size > 1024:

            return str(p)



    # Download from Object Storage fallback (multi-node architecture)

    try:

        from app.services.s3_service import storage_manager

        s3_candidates = [

            f"dubbing/{video_id}/dubbed_audio_{lang_clean}.wav",

            f"dubbing/{video_id}/dubbed_audio_{language}.wav",

            f"outputs/tts_{video_id}/tts_{lang_clean}.wav",

            f"outputs/tts_{video_id}/tts_{language}.wav",

            f"tts_{video_id}/tts_{lang_clean}.wav",

        ]

        target_path = tts_dir / f"tts_{lang_clean}.wav"

        tts_dir.mkdir(parents=True, exist_ok=True)

        for s3_key in s3_candidates:

            if storage_manager.download_file(s3_key, str(target_path)):

                if target_path.exists() and target_path.stat().st_size > 1024:

                    logger.info(f"Successfully downloaded TTS audio for video #{video_id} from Object Storage ({s3_key}) -> {target_path}")

                    return str(target_path)

    except Exception as e:

        logger.warning(f"Could not download TTS audio for video #{video_id} from storage: {e}")



    return None





def resolve_bgm_audio_path(video_id: int, fallback_path: Optional[str] = None) -> Optional[str]:

    """Resolve BGM / no_vocals audio path on local disk, or auto-download from Object Storage (MinIO/S3)."""

    if fallback_path and os.path.exists(fallback_path) and os.path.getsize(fallback_path) > 1024:

        return fallback_path



    bgm_dir = OUTPUT_DIR / f"audio_{video_id}"

    if bgm_dir.exists():

        for pat in ["*no_vocals*.wav", "*bgm*.wav", "*instrumental*.wav", "*background*.wav"]:

            matches = list(bgm_dir.glob(pat))

            if matches and matches[0].stat().st_size > 1024:

                return str(matches[0])

        htdemucs_dir = bgm_dir / "htdemucs"

        if htdemucs_dir.exists():

            for subdir in htdemucs_dir.iterdir():

                if subdir.is_dir():

                    for pat in ["*no_vocals*.wav", "*bgm*.wav", "*instrumental*.wav", "*background*.wav"]:

                        matches = list(subdir.glob(pat))

                        if matches and matches[0].stat().st_size > 1024:

                            return str(matches[0])



    # Download from Object Storage fallback

    try:

        from app.services.s3_service import storage_manager

        s3_candidates = [

            f"audio/{video_id}/no_vocals.wav",

            f"audio/{video_id}/bgm.wav",

        ]

        target_path = bgm_dir / "no_vocals.wav"

        bgm_dir.mkdir(parents=True, exist_ok=True)

        for s3_key in s3_candidates:

            if storage_manager.download_file(s3_key, str(target_path)):

                if target_path.exists() and target_path.stat().st_size > 1024:

                    logger.info(f"Successfully downloaded BGM audio for video #{video_id} from Object Storage ({s3_key}) -> {target_path}")

                    return str(target_path)

    except Exception as e:

        logger.warning(f"Could not download BGM audio for video #{video_id} from storage: {e}")



    return None





def resolve_subtitle_path(video_id: int, language: str = "vi", fallback_path: Optional[str] = None) -> Optional[str]:

    """Resolve subtitle path on local disk, or auto-download from Object Storage (MinIO/S3)."""

    lang_clean = (language or "vi").lower().strip().split("-")[0].split("_")[0]

    cand_dir = OUTPUT_DIR / f"transcript_{video_id}"

    if cand_dir.exists():

        for ext in [".ass", ".srt", ".vtt"]:

            sub_file = cand_dir / f"subtitles_{lang_clean}{ext}"

            if sub_file.exists() and sub_file.stat().st_size > 10:

                return str(sub_file)

    if fallback_path and os.path.exists(fallback_path) and os.path.getsize(fallback_path) > 10:

        return fallback_path



    # Download from Object Storage fallback

    try:

        from app.services.s3_service import storage_manager

        cand_dir.mkdir(parents=True, exist_ok=True)

        for ext in [".ass", ".srt"]:

            target_path = cand_dir / f"subtitles_{lang_clean}{ext}"

            s3_candidates = [

                f"subtitles/{video_id}/subtitles_{lang_clean}{ext}",

                f"subtitles/{video_id}/subtitles_{language}{ext}",

            ]

            for s3_key in s3_candidates:

                if storage_manager.download_file(s3_key, str(target_path)):

                    if target_path.exists() and target_path.stat().st_size > 10:

                        logger.info(f"Successfully downloaded subtitle for video #{video_id} from Object Storage ({s3_key}) -> {target_path}")

                        return str(target_path)

    except Exception as e:

        logger.warning(f"Could not download subtitle for video #{video_id} from storage: {e}")



    return None





class PipelineTask(Task):

    _db = None

    

    @property

    def db(self) -> DatabaseSession:

        if self._db is None:

            self._db = DatabaseSession()

        return self._db

    

    def after_return(self, status, retval, task_id, args, kwargs, einfo):

        if self._db is not None:

            self._db.close()

            self._db = None





def _send_task_notification(

    user_id: int,

    video_id: int,

    title: str,

    message: str,

    step: str,

    status: str,

    error: Optional[str] = None,

    language: Optional[str] = None,

    db: Optional[DatabaseSession] = None,

) -> None:

    """Safely dispatch in-app and email notifications from Celery worker tasks."""

    try:

        from app.services.notification_service import create_notification

        project_id = None

        video_title = None

        project_name = None

        if db is not None:

            try:

                v = db.query(Video).filter(Video.id == video_id).first()

                if v:

                    video_title = getattr(v, "title", None) or (v.get("title") if isinstance(v, dict) else None)

                    if getattr(v, "project_id", None):

                        project_id = v.project_id

                        from app.models import Project

                        p = db.query(Project).filter(Project.id == project_id).first()

                        if p:

                            project_name = getattr(p, "name", None) or (p.get("name") if isinstance(p, dict) else None)

            except Exception:

                pass



        # Fallback SQL for video title and project name if not yet found

        if not video_title or not project_name:

            try:

                from app.core.database import get_connection

                c_temp = get_connection()

                try:

                    with c_temp.cursor() as cur:

                        cur.execute(

                            """

                            SELECT v.title, v.project_id, p.name

                            FROM videos v

                            LEFT JOIN projects p ON p.id = v.project_id

                            WHERE v.id = %s;

                            """,

                            (video_id,),

                        )

                        v_row = cur.fetchone()

                        if v_row:

                            if not video_title and v_row[0]:

                                video_title = v_row[0]

                            if not project_id and v_row[1]:

                                project_id = v_row[1]

                            if not project_name and v_row[2]:

                                project_name = v_row[2]

                finally:

                    c_temp.close()

            except Exception:

                pass



        action_url = (

            f"/workspace/project/{project_id}/video/{video_id}"

            if project_id

            else f"/workspace/video/{video_id}/editor"

        )



        # Retrieve user remaining quota and consumed quota

        quota_remaining = None

        quota_consumed = None

        started_at_str = None

        finished_at_str = None

        duration_formatted = None

        pipeline_models = None

        languages_str = f"Mục tiêu: {language.upper()}" if language else None



        try:

            from app.core.database import get_connection

            conn = get_connection()

            try:

                with conn.cursor() as cur:

                    # 1. Pipeline Config: models and languages

                    cur.execute(

                        """

                        SELECT separation_model, stt_model, translation_model, tts_model, source_language, target_language

                        FROM video_pipeline_configs

                        WHERE video_id = %s;

                        """,

                        (video_id,),

                    )

                    cfg_row = cur.fetchone()

                    if cfg_row:

                        sep_m, stt_m, trans_m, tts_m, s_lang, t_lang = cfg_row

                        pipeline_models = f"STT: {stt_m or 'large-v3'} | Dịch: {trans_m or 'NLLB-200'} | TTS: {tts_m or 'Edge-TTS'}"

                        if not languages_str and (s_lang or t_lang):

                            languages_str = f"{s_lang or 'Tự động'} ➔ {t_lang or 'vi'}"



                    # 2. Pipeline Timestamps: started_at, finished_at, duration

                    cur.execute(

                        """

                        SELECT started_at, finished_at, created_at

                        FROM pipeline_jobs

                        WHERE video_id = %s

                        ORDER BY created_at DESC

                        LIMIT 1;

                        """,

                        (video_id,),

                    )

                    job_row = cur.fetchone()

                    if job_row:

                        j_start, j_finish, j_created = job_row

                        start_time = j_start or j_created

                        end_time = j_finish or datetime.now(timezone.utc)

                        if start_time:

                            started_at_str = start_time.strftime("%d/%m/%Y %H:%M:%S")

                        if end_time:

                            finished_at_str = end_time.strftime("%d/%m/%Y %H:%M:%S")

                        if start_time and end_time:

                            # Handle timezone differences if any

                            try:

                                total_seconds = int((end_time - start_time).total_seconds())

                                if total_seconds < 0:

                                    total_seconds = abs(total_seconds)

                                m, s = divmod(total_seconds, 60)

                                duration_formatted = f"{m} phút {s} giây" if m > 0 else f"{s} giây"

                            except Exception:

                                pass



                    # 3. Quota Consumed for this video

                    cur.execute(

                        """

                        SELECT credits_deducted, description

                        FROM credit_audit_logs

                        WHERE video_id = %s

                        ORDER BY id DESC

                        LIMIT 1;

                        """,

                        (video_id,),

                    )

                    audit_row = cur.fetchone()

                    if audit_row:

                        quota_consumed = audit_row[0]



                    # 4. Detect if video is part of a batch job

                    video_batch_id = None

                    try:

                        cur.execute(

                            """

                            SELECT batch_id FROM batch_job_items WHERE video_id = %s LIMIT 1;

                            """,

                            (video_id,),

                        )

                        b_row = cur.fetchone()

                        if b_row and b_row[0]:

                            video_batch_id = str(b_row[0])

                    except Exception:

                        pass

            finally:

                conn.close()

        except Exception as query_err:

            logger.warning(f"[CeleryNotification] Could not query enriched metadata: {query_err}")



        # 4. Quota remaining

        try:

            from app.services.subscription_service import get_user_effective_quota

            eq = get_user_effective_quota(user_id)

            if eq:

                words_dict = eq.get("words")

                if words_dict and isinstance(words_dict, dict):

                    quota_remaining = words_dict.get("remaining_words")

                if quota_remaining is None:

                    quota_remaining = eq.get("remaining_words")

        except Exception as q_err:

            logger.warning(f"[CeleryNotification] Could not get remaining quota: {q_err}")



        meta = {

            "video_id": video_id,

            "video_title": video_title or f"Video #{video_id}",

            "project_name": project_name,

            "step": step,

            "status": status,

            "event": "pipeline_success" if status == "completed" else "pipeline_failed",

            "started_at": started_at_str,

            "finished_at": finished_at_str,

            "duration_formatted": duration_formatted,

            "words_used": quota_consumed,

            "quota_consumed": quota_consumed,

            "quota_remaining": quota_remaining,

            "pipeline_models": pipeline_models,

            "languages": languages_str,

            "batch_id": video_batch_id,

            "is_batch": bool(video_batch_id),

        }

        if language and not languages_str:

            meta["language"] = language

            meta["languages"] = f"Mục tiêu: {language.upper()}"

        if error:

            meta["error"] = error[:300]



        create_notification(

            user_id=user_id,

            type="pipeline",

            title=title,

            message=message,

            action_url=action_url,

            target_type="video",

            target_id=str(video_id),

            metadata=meta,

            background_tasks=None,

        )

        logger.info(

            "[CeleryNotification] Dispatched notification for video %d, user %d, step %s, status %s",

            video_id,

            user_id,

            step,

            status,

        )

    except Exception as n_err:

        logger.warning(

            "[CeleryNotification] Could not dispatch task notification for video %d: %s",

            video_id,

            n_err,

        )





@celery_app.task(bind=True, base=PipelineTask, name="task_pipeline_completed_step",

                 soft_time_limit=1800, time_limit=2400)

def task_pipeline_completed_step(

    self,

    last_step_result: Any,

    video_id: int,

    user_id: int,

    job_id: Optional[str] = None,

    batch_id: Optional[str] = None,

    batch_item_id: Optional[str] = None,

):

    """

    Final callback executed when all sequential Celery steps in the pipeline complete.

    Builds FAISS embeddings, finalizes Job and Video records, updates Batch progress,

    and dispatches success notifications.

    """

    db = self.db

    logger.info(f"[PipelineCallback] Finalizing completed pipeline for Video #{video_id} (Job: {job_id})")

    job_service = JobService(db)



    job = None

    if job_id:

        try:

            job_uuid = uuid.UUID(job_id) if isinstance(job_id, str) else job_id

            job = job_service.get_job(job_uuid)

        except Exception as je:

            logger.warning(f"Could not load job {job_id}: {je}")



    # Build FAISS Vector Embeddings for Semantic Search & RAG

    try:

        from app.services.faiss_vector_service import FaissVectorService

        vec_service = FaissVectorService(db=db)

        indexed_count = vec_service.index_video_segments(video_id=video_id)

        logger.info(f"[FAISS] Indexed {indexed_count} chunks for Video #{video_id}")

    except Exception as faiss_err:

        logger.warning(f"[FAISS] Automatic indexing failed for video #{video_id}: {faiss_err}")



    # Finalize Job Status

    if job:

        try:

            job_service.update_job_status(job.id, JobStatus.COMPLETED, progress=100)

            job_service.log_task(job.id, "pipeline_complete", "success", "Video pipeline completed across all Celery workers")

        except Exception as err:

            logger.warning(f"Could not finalize job {job_id}: {err}")



    # Update Video Status

    try:

        from app.models.enums import VideoStatus

        video = db.query(Video).filter(Video.id == video_id).first()

        if video:

            video.status = VideoStatus.COMPLETED.value

            video.progress = 100

            db.commit()

    except Exception as v_err:

        logger.warning(f"Could not update video {video_id} status: {v_err}")



    # Update Batch Job Item if this video was part of a Batch

    if batch_id and batch_item_id:

        try:

            from app.core.database import get_connection

            conn = get_connection()

            try:

                with conn.cursor() as cur:

                    cur.execute(

                        """

                        UPDATE batch_job_items

                        SET status = 'completed', progress = 100, finished_at = NOW(), updated_at = NOW()

                        WHERE id = %s;

                        """,

                        (batch_item_id,),

                    )

                    cur.execute(

                        """

                        UPDATE batch_jobs

                        SET completed_videos = (SELECT COUNT(*) FROM batch_job_items WHERE batch_id = %s AND status = 'completed'),

                            updated_at = NOW()

                        WHERE id = %s;

                        """,

                        (batch_id, batch_id),

                    )

                    conn.commit()



                    # Check if all items are completed or failed

                    cur.execute("SELECT COUNT(*) FROM batch_job_items WHERE batch_id = %s AND status IN ('pending', 'processing');", (batch_id,))

                    pending_row = cur.fetchone()

                    remaining_count = pending_row[0] if pending_row else 0



                    if remaining_count == 0:

                        cur.execute(

                            """

                            UPDATE batch_jobs

                            SET status = 'completed', finished_at = NOW(), updated_at = NOW()

                            WHERE id = %s;

                            """,

                            (batch_id,),

                        )

                        conn.commit()



                        # Dispatch Batch Summary Notification

                        try:

                            from app.services.notification_service import create_notification

                            cur.execute(

                                """

                                SELECT bj.name, bj.total_videos, bj.completed_videos, bj.failed_videos, bj.project_id, bj.started_at, bj.finished_at, bj.created_at, p.name

                                FROM batch_jobs bj

                                LEFT JOIN projects p ON p.id = bj.project_id

                                WHERE bj.id = %s;

                                """,

                                (batch_id,),

                            )

                            bj = cur.fetchone()

                            if bj:

                                b_name, b_total, b_comp, b_fail, b_pid, b_start, b_finish, b_created, p_name = bj

                                b_msg = f"Tiến trình Batch '{b_name}' đã xử lý xong {b_comp}/{b_total} video thành công."

                                if b_fail and b_fail > 0:

                                    b_msg += f" Có {b_fail} video thất bại."

                                

                                # Calculate batch duration

                                b_start_time = b_start or b_created

                                b_end_time = b_finish or datetime.now(timezone.utc)

                                b_duration_str = None

                                if b_start_time and b_end_time:

                                    try:

                                        total_sec = int((b_end_time - b_start_time).total_seconds())

                                        if total_sec < 0:

                                            total_sec = abs(total_sec)

                                        bm, bs = divmod(total_sec, 60)

                                        b_duration_str = f"{bm} phút {bs} giây" if bm > 0 else f"{bs} giây"

                                    except Exception:

                                        pass



                                # Calculate total quota consumed across all videos in this batch

                                b_quota_consumed = 0

                                try:

                                    cur.execute(

                                        """

                                        SELECT COALESCE(SUM(credits_deducted), 0)

                                        FROM credit_audit_logs

                                        WHERE description LIKE %s;

                                        """,

                                        (f"%{str(batch_id)[:8]}%",),

                                    )

                                    q_row = cur.fetchone()

                                    if q_row:

                                        b_quota_consumed = int(q_row[0])

                                except Exception:

                                    pass



                                # Get user remaining quota

                                b_quota_remaining = None

                                try:

                                    from app.services.subscription_service import get_user_effective_quota

                                    eq_b = get_user_effective_quota(user_id)

                                    if eq_b and "words" in eq_b:

                                        b_quota_remaining = eq_b["words"].get("remaining_words")

                                except Exception:

                                    pass



                                create_notification(

                                    user_id=user_id,

                                    type="batch",

                                    title=f"Xử lý hàng loạt hoàn tất: {b_name}",

                                    message=b_msg,

                                    action_url=f"/workspace/project/{b_pid}" if b_pid else "/workspace",

                                    target_type="batch",

                                    metadata={

                                        "batch_id": batch_id,

                                        "name": b_name,

                                        "project_name": p_name,

                                        "status": "completed",

                                        "event": "pipeline_success",

                                        "batch_summary": f"{b_comp}/{b_total} video thành công ({b_fail} lỗi)",

                                        "started_at": b_start_time.strftime("%d/%m/%Y %H:%M:%S") if b_start_time else None,

                                        "finished_at": b_end_time.strftime("%d/%m/%Y %H:%M:%S") if b_end_time else None,

                                        "duration_formatted": b_duration_str,

                                        "quota_consumed": b_quota_consumed if b_quota_consumed > 0 else None,

                                        "words_used": b_quota_consumed if b_quota_consumed > 0 else None,

                                        "quota_remaining": b_quota_remaining,

                                    },

                                    background_tasks=None,

                                )

                        except Exception as n_b_err:

                            logger.warning(f"Could not dispatch batch completion notification: {n_b_err}")

            finally:

                conn.close()

            logger.info(f"[BatchEngine] Updated batch item {batch_item_id} for Video #{video_id} as completed.")

        except Exception as b_err:

            logger.warning(f"Could not update batch progress for item {batch_item_id}: {b_err}")



    # Send Notification

    _send_task_notification(

        user_id=user_id,

        video_id=video_id,

        title=f"Xử lý video hoàn tất (Video #{video_id})",

        message=f"Toàn bộ quy trình xử lý phân tán cho video #{video_id} đã hoàn tất thành công.",

        step="full_pipeline",

        status="completed",

        db=db,

    )



    return {

        "status": "completed",

        "video_id": video_id,

        "job_id": str(job.id) if job else job_id,

        "message": "Full distributed pipeline executed successfully across Celery workers",

        "last_step_result": last_step_result,

    }





@celery_app.task(bind=True, base=PipelineTask, name="task_pipeline_failed_step",

                 soft_time_limit=600, time_limit=900)

def task_pipeline_failed_step(

    self,

    *args,

    request: Any = None,

    exc: Any = None,

    traceback: Any = None,

    video_id: int,

    user_id: int,

    job_id: Optional[str] = None,

    batch_id: Optional[str] = None,

    batch_item_id: Optional[str] = None,

    **kwargs,

):

    """

    Error callback (link_error) executed if any step in the pipeline chain fails.

    Handles Celery link_error whether passed as positional args or kwargs.

    """

    # Extract exc / request from positional args if provided by Celery errback

    task_id_failed = None

    if args:

        if len(args) == 1:

            # Celery 5 passes failed task_id as first arg

            task_id_failed = args[0]

            try:

                failed_res = celery_app.AsyncResult(str(task_id_failed))

                if failed_res.result:

                    exc = failed_res.result

            except Exception:

                pass

            if not exc:

                exc = args[0]

        elif len(args) >= 3:

            # Celery classic: (request, exc, traceback)

            request = request or args[0]

            exc = exc or args[1]

            traceback = traceback or args[2]



    db = self.db

    error_msg = str(exc) if exc else "Pipeline task failed"

    if task_id_failed and error_msg == str(task_id_failed):

        # Fallback if Celery backend didn't return exc directly

        try:

            failed_res = celery_app.AsyncResult(str(task_id_failed))

            if failed_res.traceback:

                error_msg = failed_res.traceback.strip().split("\n")[-1]

            elif failed_res.result:

                error_msg = str(failed_res.result)

        except Exception:

            pass

    logger.error(f"[PipelineCallback] Pipeline failed for Video #{video_id}: {error_msg}")



    job_service = JobService(db)

    if job_id:

        try:

            job_uuid = uuid.UUID(job_id) if isinstance(job_id, str) else job_id

            job_service.update_job_status(job_uuid, JobStatus.FAILED, error_message=error_msg)

        except Exception as db_err:

            logger.warning(f"Could not mark job {job_id} as failed: {db_err}")



    # Update Batch Job Item if this video was part of a Batch

    if batch_id and batch_item_id:

        try:

            from app.core.database import get_connection

            conn = get_connection()

            try:

                with conn.cursor() as cur:

                    cur.execute(

                        """

                        UPDATE batch_job_items

                        SET status = 'failed', error_message = %s, finished_at = NOW(), updated_at = NOW()

                        WHERE id = %s;

                        """,

                        (error_msg[:500], batch_item_id),

                    )

                    cur.execute(

                        """

                        UPDATE batch_jobs

                        SET failed_videos = (SELECT COUNT(*) FROM batch_job_items WHERE batch_id = %s AND status = 'failed'),

                            updated_at = NOW()

                        WHERE id = %s;

                        """,

                        (batch_id, batch_id),

                    )

                    conn.commit()

            finally:

                conn.close()

        except Exception as b_err:

            logger.warning(f"Could not update failed batch item {batch_item_id}: {b_err}")



    # Refund word quota on failure

    try:

        from app.services.subscription_service import refund_user_words, get_model_word_multiplier

        from app.core.tokenizer import TokenizerService

        from app.models import VideoPipelineConfig

        video = db.query(Video).filter(Video.id == video_id).first()

        dur = (video.duration or 60.0) if video else 60.0

        v_cfg = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

        m_mult = 1

        if v_cfg:

            stt_m = get_model_word_multiplier(v_cfg.stt_model or "whisperx_large_v3", default_multiplier=1)

            trans_m = get_model_word_multiplier(v_cfg.translation_model or "nllb_200_1.3b", default_multiplier=1)

            tts_m = get_model_word_multiplier(v_cfg.tts_model or "xtts_v2", default_multiplier=1)

            m_mult = max(1, stt_m + trans_m + tts_m)

        words_to_refund = TokenizerService.estimate_video_words(dur) * m_mult

        refund_user_words(

            user_id=user_id,

            words_amount=words_to_refund,

            description=f"Hoàn hạn mức từ khi xử lý thất bại video #{video_id}",

            video_id=video_id,

            job_id=job_id,

        )

    except Exception as ref_err:

        logger.warning(f"Could not refund words for failed video {video_id}: {ref_err}")



    _send_task_notification(

        user_id=user_id,

        video_id=video_id,

        title=f"Xử lý video thất bại (Video #{video_id})",

        message=f"Quy trình xử lý cho video #{video_id} gặp sự cố: {error_msg[:120]}",

        step="full_pipeline",

        status="failed",

        error=error_msg,

        db=db,

    )





def create_distributed_video_pipeline_chain(

    video_id: int,

    user_id: int,

    job_id: str,

    target_lang: str = "vi",

    enable_diarization: bool = True,

    stt_model: Optional[str] = None,

    translation_model: Optional[str] = None,

    tts_model: Optional[str] = None,

    voice_speed: float = 1.0,

    speaker_id: Optional[int] = None,

    burn_subtitles: bool = True,

    batch_id: Optional[str] = None,

    batch_item_id: Optional[str] = None,

):

    """

    Constructs a distributed Celery Canvas Chain that routes each step to its

    dedicated Celery worker queue:

      Step 1: task_extract_audio_step      -> queue_media

      Step 2: task_transcribe_step         -> queue_stt

      Step 3: task_translate_step          -> queue_translate

      Step 4: task_generate_tts_step       -> queue_tts (if dubbing enabled)

      Step 5: task_dub_mux_step            -> queue_media

      Step 6: task_pipeline_completed_step -> queue_pipeline

    """

    from celery import chain



    steps = []



    # Step 1: Media Worker (Extraction & Demucs Separation)

    steps.append(task_extract_audio_step.si(video_id=video_id, user_id=user_id, job_id=job_id))



    # Step 2: STT Worker (Whisper Transcription & Diarization)

    steps.append(task_transcribe_step.si(

        video_id=video_id,

        user_id=user_id,

        enable_diarization=enable_diarization,

        job_id=job_id,

        stt_model=stt_model

    ))



    # Step 3: Translate Worker (NLLB / LLM Translation)

    steps.append(task_translate_step.si(

        video_id=video_id,

        user_id=user_id,

        target_language=target_lang,

        model=translation_model,

        job_id=job_id

    ))



    # Step 4: TTS Worker (Voice synthesis if enabled)

    if tts_model and tts_model != "none":

        steps.append(task_generate_tts_step.si(

            video_id=video_id,

            user_id=user_id,

            language=target_lang,

            speaker_id=speaker_id,

            speed=voice_speed,

            job_id=job_id,

            model=tts_model

        ))



    # Step 5: Media Worker (Dubbing, Subtitle burning, FFmpeg NVENC Muxing)

    steps.append(task_dub_mux_step.si(

        video_id=video_id,

        user_id=user_id,

        language=target_lang,

        burn_subtitles=burn_subtitles,

        job_id=job_id

    ))



    # Final Step: Pipeline Completion Callback

    steps.append(task_pipeline_completed_step.s(

        video_id=video_id,

        user_id=user_id,

        job_id=job_id,

        batch_id=batch_id,

        batch_item_id=batch_item_id,

    ))



    workflow = chain(*steps)

    workflow.link_error(task_pipeline_failed_step.s(

        video_id=video_id,

        user_id=user_id,

        job_id=job_id,

        batch_id=batch_id,

        batch_item_id=batch_item_id,

    ))

    return workflow





@celery_app.task(bind=True, base=PipelineTask, name="process_video_pipeline", 

                 max_retries=3, soft_time_limit=7200, time_limit=7800)

def process_video_pipeline(self, video_id: int, user_id: int, job_id: Optional[str] = None):

    """

    Master Dispatcher for single video pipeline.

    Constructs and dispatches the distributed Celery chain across worker queues

    (queue_media, queue_stt, queue_translate, queue_tts) instead of executing in-process.

    """

    db = self.db

    

    try:

        cuda_available = torch.cuda.is_available()

        logger.info(f"Dispatching distributed pipeline for video {video_id} using {'GPU' if cuda_available else 'CPU'}")

        

        self.update_state(

            state="STARTED", 

            meta={

                "video_id": video_id, 

                "status": "initializing",

                "device": "GPU" if cuda_available else "CPU"

            }

        )

        

        job_service = JobService(db)

        config = db.query(VideoPipelineConfig).filter(

            VideoPipelineConfig.video_id == video_id

        ).first()

        

        if not config:

            raise ValueError(f"No pipeline config found for video {video_id}")

        

        target_lang = config.target_language if config and getattr(config, "target_language", None) else "vi"

        source_lang = config.source_language if config and getattr(config, "source_language", None) else "en"

        stt_model = getattr(config, "stt_model", None) or "whisper_medium"

        enable_diarization = bool(getattr(config, "diarization_model", True))

        translation_model = getattr(config, "translation_model", None) or "nllb_200_1.3b"

        tts_model = getattr(config, "tts_model", None) or "coqui_xtts_v2"

        voice_speed = float(getattr(config, "voice_speed", 1.0) or 1.0)

        burn_subtitles = bool(getattr(config, "auto_generate_subtitles", True))



        job = None

        if job_id:

            try:

                job_uuid = uuid.UUID(job_id) if isinstance(job_id, str) else job_id

                job = job_service.get_job(job_uuid)

            except Exception as e:

                logger.warning(f"Could not load job {job_id}: {e}")



        if not job:

            job = job_service.create_job(

                video_id=video_id,

                triggered_by=user_id,

                config={

                    "target_language": target_lang,

                    "source_language": source_lang,

                    "celery_task_id": self.request.id,

                    "device": "GPU" if cuda_available else "CPU"

                }

            )

            logger.info(f"Job created: {job.id} for video {video_id}")

        else:

            job_config = job.config_json or {}

            if isinstance(job_config, str):

                import json

                try:

                    job_config = json.loads(job_config)

                except Exception:

                    job_config = {}

            job_config["celery_task_id"] = self.request.id

            job_config["device"] = "GPU" if cuda_available else "CPU"

            job.config_json = job_config

            job.status = JobStatus.PROCESSING.value

            db.commit()

            logger.info(f"Reusing existing Job: {job.id} for video {video_id}")

        

        self.update_state(

            state="PROCESSING",

            meta={

                "job_id": str(job.id),

                "video_id": video_id,

                "current_step": "dispatching_pipeline_chain",

                "progress": 5,

                "device": "GPU" if cuda_available else "CPU"

            }

        )



        # Build distributed workflow chain across worker queues

        workflow = create_distributed_video_pipeline_chain(

            video_id=video_id,

            user_id=user_id,

            job_id=str(job.id),

            target_lang=target_lang,

            enable_diarization=enable_diarization,

            stt_model=stt_model,

            translation_model=translation_model,

            tts_model=tts_model,

            voice_speed=voice_speed,

            burn_subtitles=burn_subtitles,

        )



        # Dispatch asynchronous Celery chain

        chain_async_result = workflow.apply_async()

        logger.info(f"[PipelineDispatcher] Launched Celery Chain {chain_async_result.id} for Video #{video_id}")



        return {

            "status": "dispatched",

            "job_id": str(job.id),

            "video_id": video_id,

            "chain_task_id": str(chain_async_result.id),

            "message": "Distributed pipeline chain dispatched across Celery workers",

        }

        

    except Exception as e:

        error_msg = str(e)

        logger.error(f"Pipeline dispatch failed for video {video_id}: {error_msg}")

        

        try:

            job_service = JobService(db)

            job = db.query(PipelineJob).filter(

                PipelineJob.video_id == video_id

            ).order_by(desc(PipelineJob.created_at)).first()

            if job:

                job_service.update_job_status(job.id, JobStatus.FAILED, error_message=error_msg)

        except Exception as db_error:

            logger.warning(f"Could not update job status: {db_error}")



        _send_task_notification(

            user_id=user_id,

            video_id=video_id,

            title=f"Xử lý video thất bại (Video #{video_id})",

            message=f"Quy trình xử lý cho video #{video_id} gặp sự cố: {error_msg[:120]}",

            step="full_pipeline",

            status="failed",

            error=error_msg,

            db=db,

        )

        raise





@celery_app.task(bind=True, base=PipelineTask, name="task_extract_audio_step",

                 max_retries=2, soft_time_limit=1800, time_limit=2400)

def task_extract_audio_step(self, video_id: int, user_id: int, job_id: Optional[str] = None):

    """Asynchronous Audio & Vocal Extraction (Demucs) step in background worker."""

    db = self.db

    job = None

    try:

        job_service = JobService(db)

        if job_id:

            try:

                job_uuid = uuid.UUID(job_id) if isinstance(job_id, str) else job_id

                job = job_service.get_job(job_uuid)

            except Exception as e:

                logger.warning(f"Could not load job {job_id}: {e}")



        if not job:

            job = job_service.create_job(

                video_id=video_id,

                triggered_by=user_id,

                config={

                    "celery_task_id": self.request.id,

                    "mode": "single_step",

                    "step": "audio_extract"

                },

                step="audio_extract"

            )

        else:

            job_cfg = job.config_json or {}

            if isinstance(job_cfg, str):

                import json

                try:

                    job_cfg = json.loads(job_cfg)

                except Exception:

                    job_cfg = {}

            job_cfg["celery_task_id"] = self.request.id

            job_cfg["mode"] = "single_step"

            job_cfg["step"] = "audio_extract"

            job.config_json = job_cfg

            job.status = JobStatus.PROCESSING.value

            job.current_step = "audio_extract"

            db.commit()



        job_service.log_task(job.id, "audio_extract", "running", "Extracting audio and separating vocal track...")

        self.update_state(

            state="PROCESSING",

            meta={"step": "audio_extract", "progress": 20, "message": "Extracting audio from video..."}

        )



        video = db.query(Video).filter(Video.id == video_id).first()

        if not video:

            raise ValueError(f"Video #{video_id} not found")



        from app.core.config import OUTPUT_DIR, UPLOAD_DIR

        from app.services import AudioService

        import shutil



        # Locate input video file

        video = db.query(Video).filter(Video.id == video_id).first()

        if not video:

            raise ValueError(f"Video #{video_id} not found")



        video_path = resolve_video_input_path(video, UPLOAD_DIR)

        if not video_path:

            raise ValueError(f"Original video file not found for video #{video_id}")



        audio_service = AudioService()

        output_dir = OUTPUT_DIR / f"audio_{video_id}"

        output_dir.mkdir(parents=True, exist_ok=True)

        raw_audio_path = output_dir / "audio.wav"



        audio_service.extract_audio(video_path, str(raw_audio_path))

        video.extracted_vocal_path = str(raw_audio_path)

        video.current_step = "audio_extract"

        video.progress = max(int(video.progress or 0), 25)

        db.commit()



        # Optional separate if needed

        vocal_path = str(raw_audio_path)

        bgm_path = None

        try:

            self.update_state(

                state="PROCESSING",

                meta={"step": "audio_extract", "progress": 50, "message": "Separating vocal and background music (Demucs)..."}

            )

            config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

            demucs_model = config.demucs_model if config and getattr(config, "demucs_model", None) else "htdemucs"

            vocal_path, bgm_path = audio_service.separate_vocal_bgm(str(raw_audio_path), str(output_dir), model_name=demucs_model)

            video.extracted_vocal_path = vocal_path

            video.background_music_path = bgm_path

            db.commit()

        except Exception as sep_err:

            logger.warning(f"Demucs separation skipped or failed in task_extract_audio_step, using raw audio: {sep_err}")



        job_service.log_task(job.id, "audio_extract", "success", "Audio and vocals extracted successfully")

        from app.models.enums import JobStep

        job_service.update_job_status(job.id, JobStatus.COMPLETED, progress=25, current_step=JobStep.AUDIO_EXTRACT, is_full_pipeline=False)



        # Upload to Object Storage

        try:

            from app.services.s3_service import storage_manager

            if vocal_path and os.path.exists(vocal_path):

                storage_manager.upload_file(vocal_path, f"audio/{video_id}/vocals.wav", "audio/wav")

            if bgm_path and os.path.exists(bgm_path):

                storage_manager.upload_file(bgm_path, f"audio/{video_id}/no_vocals.wav", "audio/wav")

        except Exception as s3_err:

            logger.warning(f"Could not upload separated audio to Object Storage: {s3_err}")



        _send_task_notification(

            user_id=user_id,

            video_id=video_id,

            title=f"Trích xuất âm thanh hoàn tất (Video #{video_id})",

            message=f"Đã trích xuất và bóc tách âm thanh thành công cho video #{video_id}.",

            step="audio_extract",

            status="completed",

            db=db,

        )



        return {

            "status": "completed",

            "video_id": video_id,

            "vocal_path": vocal_path,

            "bgm_path": bgm_path,

            "audio_path": str(raw_audio_path),

            "message": "Audio extracted successfully"

        }



    except Exception as e:

        error_msg = str(e)

        logger.error(f" Audio extraction failed for video {video_id}: {error_msg}")

        if job:

            try:

                job_service.log_task(job.id, "audio_extract", "failed", error_trace=error_msg)

                job_service.update_job_status(job.id, JobStatus.FAILED, error_message=error_msg)

            except Exception:

                pass



        _send_task_notification(

            user_id=user_id,

            video_id=video_id,

            title=f"Trích xuất âm thanh thất bại (Video #{video_id})",

            message=f"Trích xuất âm thanh cho video #{video_id} thất bại: {error_msg[:120]}",

            step="audio_extract",

            status="failed",

            error=error_msg,

            db=db,

        )

        raise





@celery_app.task(bind=True, base=PipelineTask, name="task_transcribe_step", 

                 max_retries=1, soft_time_limit=1800, time_limit=2400)

def task_transcribe_step(self, video_id: int, user_id: int, enable_diarization: bool = True, job_id: Optional[str] = None, stt_model: Optional[str] = None):

    """Execute Whisper STT and Pyannote diarization as a decoupled, asynchronous step."""

    db = self.db

    job_service = JobService(db)

    from app.core.config import OUTPUT_DIR, UPLOAD_DIR

    

    try:

        cuda_avail = torch.cuda.is_available()

        logger.info(f"[task_transcribe_step] Starting STT for video {video_id} on {'GPU' if cuda_avail else 'CPU'}")

        

        self.update_state(

            state="PROCESSING",

            meta={

                "step": "transcript",

                "progress": 10,

                "message": "Initializing audio and speech models...",

                "device": "GPU" if cuda_avail else "CPU"

            }

        )



        job = None

        if job_id:

            try:

                job_uuid = uuid.UUID(job_id) if isinstance(job_id, str) else job_id

                job = job_service.get_job(job_uuid)

            except Exception as je:

                logger.warning(f"Could not load job {job_id}: {je}")



        if not job:

            job = job_service.create_job(

                video_id=video_id,

                triggered_by=user_id,

                config={

                    "celery_task_id": self.request.id,

                    "mode": "single_step",

                    "step": "transcript",

                    "device": "GPU" if cuda_avail else "CPU",

                    "enable_diarization": enable_diarization,

                    "stt_model": stt_model

                },

                step="transcript"

            )

        else:

            job_cfg = job.config_json or {}

            if isinstance(job_cfg, str):

                import json

                try:

                    job_cfg = json.loads(job_cfg)

                except Exception:

                    job_cfg = {}

            job_cfg["celery_task_id"] = self.request.id

            job_cfg["mode"] = "single_step"

            job_cfg["step"] = "transcript"

            if stt_model:

                job_cfg["stt_model"] = stt_model

            job.config_json = job_cfg

            job.status = JobStatus.PROCESSING.value

            job.current_step = "transcript"

            db.commit()



        job_service.log_task(job.id, "whisper_stt", "running", "Transcribing vocal track with Whisper...")



        video = db.query(Video).filter(Video.id == video_id).first()

        if not video:

            raise ValueError(f"Video #{video_id} not found")



        vocal_path = video.extracted_vocal_path

        if not vocal_path or not os.path.exists(vocal_path):

            canonical_audio = OUTPUT_DIR / f"audio_{video_id}" / "audio.wav"

            if canonical_audio.exists():

                vocal_path = str(canonical_audio)

                video.extracted_vocal_path = vocal_path

                db.commit()

            else:

                video_path = resolve_video_input_path(video, UPLOAD_DIR)

                if video_path and os.path.exists(video_path):

                    from app.services import AudioService

                    audio_svc = AudioService()

                    out_dir = OUTPUT_DIR / f"audio_{video_id}"

                    out_dir.mkdir(parents=True, exist_ok=True)

                    raw_out = out_dir / "audio.wav"

                    logger.info(f"[task_transcribe_step] Auto-extracting audio for video #{video_id}...")

                    audio_svc.extract_audio(video_path, str(raw_out))

                    if raw_out.exists():

                        vocal_path = str(raw_out)

                        video.extracted_vocal_path = vocal_path

                        video.current_step = "audio_extract"

                        db.commit()



        if not vocal_path or not os.path.exists(vocal_path):

            raise ValueError(f"Vocal track not ready for video #{video_id}. Audio extraction needed first.")



        # --- Milestone 1: Whisper STT ---

        from app.services.stt_service import STTService

        import json

        from datetime import datetime

        from app.models import TranscriptSegment, SpeakerProfile



        config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

        resolved_stt_model = stt_model or (config.stt_model if config and config.stt_model else "small")

        logger.info(f"Using STT model: {resolved_stt_model} for video #{video_id}")

        stt_service = STTService(model_size=resolved_stt_model)

        last_reported_pct = -1



        from app.services.progress_broadcaster import publish_video_progress



        def on_stt_progress(pct: int, current_ts: float, total_dur: float):

            nonlocal last_reported_pct

            # Direct 1-100% actual audio decoding progress without artificial scaling or clamping

            real_pct = max(1, min(100, pct))

            if real_pct != last_reported_pct and (real_pct - last_reported_pct >= 1 or real_pct >= 100):

                last_reported_pct = real_pct

                msg = f"Đang bóc băng: {real_pct}% ({int(current_ts)}s / {int(total_dur)}s)..."

                self.update_state(

                    state="PROCESSING",

                    meta={"step": "transcript", "progress": real_pct, "message": msg}

                )

                publish_video_progress(

                    video_id=video_id,

                    step="transcript",

                    progress=real_pct,

                    message=msg,

                    meta={"current_ts": current_ts, "total_dur": total_dur}

                )

                try:

                    job_service.update_job_status(

                        job.id,

                        JobStatus.PROCESSING,

                        progress=real_pct,

                        current_step=JobStep.WHISPERX,

                        is_full_pipeline=False

                    )

                except Exception:

                    pass



        init_msg = f"Bắt đầu nhận diện giọng nói (Whisper {resolved_stt_model})..."

        self.update_state(

            state="PROCESSING",

            meta={"step": "transcript", "progress": 1, "message": init_msg}

        )

        publish_video_progress(

            video_id=video_id,

            step="transcript",

            progress=1,

            message=init_msg

        )



        segments, detected_lang = stt_service.transcribe_audio(vocal_path, progress_callback=on_stt_progress)

        for seg in segments:

            if not seg.get("speaker"):

                seg["speaker"] = "SPEAKER_01"



        transcript_dir = OUTPUT_DIR / f"transcript_{video_id}"

        transcript_dir.mkdir(parents=True, exist_ok=True)

        transcript_path = transcript_dir / "transcript.json"



        with open(transcript_path, 'w', encoding='utf-8') as f:

            json.dump({"language": detected_lang, "segments": segments}, f, indent=2, ensure_ascii=False)



        # Populate DB Milestone 1

        db.query(TranscriptSegment).filter(TranscriptSegment.video_id == video_id).delete()

        db.query(SpeakerProfile).filter(SpeakerProfile.video_id == video_id).delete()

        db.flush()



        default_speaker = SpeakerProfile(

            video_id=video_id,

            speaker_label="SPEAKER_01",

            language=detected_lang,

            created_at=datetime.utcnow(),

            updated_at=datetime.utcnow()

        )

        db.add(default_speaker)

        db.flush()



        for idx, seg in enumerate(segments):

            db.add(TranscriptSegment(

                video_id=video_id,

                speaker_id=default_speaker.id,

                sequence=idx + 1,

                start_time=float(seg.get("start", 0.0)),

                end_time=float(seg.get("end", 0.0)),

                original_text=str(seg.get("text", "")).strip(),

                language=detected_lang,

                confidence=float(seg.get("confidence", 1.0)) if seg.get("confidence") is not None else 1.0,

                created_at=datetime.utcnow(),

                updated_at=datetime.utcnow()

            ))



        video.transcript_path = str(transcript_path)

        video.current_step = "transcript"

        video.progress = max(int(video.progress or 0), 40)

        db.commit()



        # Upload transcript artifact to Object Storage for persistence

        try:

            from app.services.s3_service import storage_manager

            storage_manager.upload_file(str(transcript_path), f"transcripts/{video_id}/transcript.json", "application/json")

            logger.info(f"Uploaded transcript.json to Object Storage for video {video_id}")

        except Exception as s3_err:

            logger.warning(f"Could not upload transcript.json to Object Storage: {s3_err}")



        job_service.log_task(job.id, "whisper_stt", "success", f"Transcribed {len(segments)} segments in {detected_lang}")



        # --- Milestone 2: Diarization Enrichment ---

        if enable_diarization:

            from app.services.diarization_service import DiarizationService

            diar_service = DiarizationService()

            if diar_service.is_available():

                self.update_state(

                    state="PROCESSING",

                    meta={"step": "transcript", "progress": 95, "message": "Đang phân tách người nói (Pyannote Diarization)..."}

                )

                try:

                    job_service.log_task(job.id, "diarization", "running", "Running speaker diarization...")

                    diar_segments = diar_service.diarize(vocal_path)

                    segments = diar_service.assign_speakers_to_transcript(

                        str(transcript_path), diar_segments, output_path=str(transcript_path)

                    )



                    unique_speakers = sorted(list(set(seg.get("speaker") or "SPEAKER_01" for seg in segments)))

                    if len(unique_speakers) > 1 or unique_speakers != ["SPEAKER_01"]:

                        db.query(TranscriptSegment).filter(TranscriptSegment.video_id == video_id).delete()

                        db.query(SpeakerProfile).filter(SpeakerProfile.video_id == video_id).delete()

                        db.flush()



                        speaker_id_map = {}

                        for spk_label in unique_speakers:

                            spk_prof = SpeakerProfile(

                                video_id=video_id,

                                speaker_label=spk_label,

                                language=detected_lang,

                                created_at=datetime.utcnow(),

                                updated_at=datetime.utcnow()

                            )

                            db.add(spk_prof)

                            db.flush()

                            speaker_id_map[spk_label] = spk_prof.id



                        for idx, seg in enumerate(segments):

                            spk_label = seg.get("speaker") or "SPEAKER_01"

                            db.add(TranscriptSegment(

                                video_id=video_id,

                                speaker_id=speaker_id_map.get(spk_label),

                                sequence=idx + 1,

                                start_time=float(seg.get("start", 0.0)),

                                end_time=float(seg.get("end", 0.0)),

                                original_text=str(seg.get("text", "")).strip(),

                                language=detected_lang,

                                confidence=float(seg.get("confidence", 1.0)) if seg.get("confidence") is not None else 1.0,

                                created_at=datetime.utcnow(),

                                updated_at=datetime.utcnow()

                            ))

                        db.commit()

                        job_service.log_task(job.id, "diarization", "success", f"Diarized {len(unique_speakers)} speakers")

                except Exception as de:

                    logger.warning(f"Diarization in task encountered error: {de}. Falling back to single speaker.")

                    job_service.log_task(job.id, "diarization", "failed", error_trace=str(de))



        # Index dialogue segments into FAISS Vector Search (Source Audio Language)

        try:

            from app.services.faiss_vector_service import FaissVectorService

            vec_service = FaissVectorService(db=db)

            indexed_count = vec_service.index_video_segments(video_id=video_id)

            logger.info(f" [FAISS] Indexed {indexed_count} source transcript chunks for Video #{video_id}")

        except Exception as faiss_err:

            logger.warning(f" [FAISS] Indexing failed for video #{video_id} on transcript: {faiss_err}")



        # Finalize step job

        from app.models.enums import JobStep

        job_service.update_job_status(

            job.id, 

            JobStatus.COMPLETED, 

            progress=50, 

            current_step=JobStep.WHISPERX, 

            is_full_pipeline=False

        )



        # Release Redis lock

        try:

            from app.core.config import REDIS_URL

            import redis

            r = redis.Redis.from_url(REDIS_URL)

            r.delete(f"lock:video:{video_id}:step:transcript")

        except Exception:

            pass



        # VRAM Cleanup for 8GB GPU architecture

        try:

            from app.services.stt_service import unload_whisper_models

            unload_whisper_models()

        except Exception as cl_err:

            logger.warning(f"Could not unload whisper models: {cl_err}")



        _send_task_notification(

            user_id=user_id,

            video_id=video_id,

            title=f"Bóc băng hoàn tất (Video #{video_id})",

            message=f"Đã trích xuất {len(segments)} phân đoạn phụ đề (ngôn ngữ: {detected_lang}).",

            step="transcript",

            status="completed",

            language=detected_lang,

            db=db,

        )



        return {

            "status": "completed",

            "video_id": video_id,

            "job_id": str(job.id),

            "step": "transcript",

            "total_segments": len(segments),

            "language": detected_lang,

            "message": "Transcription step completed successfully"

        }

    except Exception as e:

        error_msg = str(e)

        logger.exception(f"task_transcribe_step failed for video {video_id}: {error_msg}")

        try:

            job_service.update_job_status(job.id, JobStatus.FAILED, error_message=error_msg, is_full_pipeline=False)

        except Exception:

            pass

        # Release Redis lock on error

        try:

            from app.core.config import REDIS_URL

            import redis

            r = redis.Redis.from_url(REDIS_URL)

            r.delete(f"lock:video:{video_id}:step:transcript")

        except Exception:

            pass



        _send_task_notification(

            user_id=user_id,

            video_id=video_id,

            title=f"Bóc băng thất bại (Video #{video_id})",

            message=f"Bóc băng cho video #{video_id} thất bại: {error_msg[:120]}",

            step="transcript",

            status="failed",

            error=error_msg,

            db=db,

        )



        raise





@celery_app.task(bind=True, base=PipelineTask, name="task_translate_step",

                 max_retries=2, soft_time_limit=1800, time_limit=2400)

def task_translate_step(

    self,

    video_id: int,

    user_id: int,

    target_language: str,

    model: Optional[str] = None,

    job_id: Optional[str] = None

):

    """Asynchronous Translation step in background worker."""

    db = self.db

    job = None

    target_lang_clean = target_language.lower().strip()

    try:

        job_service = JobService(db)

        if job_id:

            try:

                job_uuid = uuid.UUID(job_id) if isinstance(job_id, str) else job_id

                job = job_service.get_job(job_uuid)

            except Exception as e:

                logger.warning(f"Could not load job {job_id}: {e}")



        if not job:

            job = job_service.create_job(

                video_id=video_id,

                triggered_by=user_id,

                config={

                    "target_language": target_lang_clean,

                    "model": model,

                    "celery_task_id": self.request.id,

                    "mode": "single_step",

                    "step": "translation"

                },

                step="translation"

            )

        else:

            job_cfg = job.config_json or {}

            if isinstance(job_cfg, str):

                import json

                try:

                    job_cfg = json.loads(job_cfg)

                except Exception:

                    job_cfg = {}

            job_cfg["celery_task_id"] = self.request.id

            job_cfg["mode"] = "single_step"

            job_cfg["step"] = "translation"

            job.config_json = job_cfg

            job.status = JobStatus.PROCESSING.value

            job.current_step = "translation"

            db.commit()



        job_service.log_task(job.id, "translation", "running", f"Translating transcript into {target_lang_clean}...")

        self.update_state(

            state="PROCESSING",

            meta={"step": "translation", "progress": 15, "message": f"Loading transcript for translation into {target_lang_clean}..."}

        )



        video = db.query(Video).filter(Video.id == video_id).first()

        if not video:

            raise ValueError(f"Video #{video_id} not found")



        from app.core.config import OUTPUT_DIR

        import json

        import shutil

        from datetime import datetime



        # Check transcript path or fallback canonical

        transcript_path = video.transcript_path

        canonical_dir = OUTPUT_DIR / f"transcript_{video_id}"

        canonical_transcript = canonical_dir / "transcript.json"

        if (not transcript_path or not os.path.exists(transcript_path)) and canonical_transcript.exists():

            transcript_path = str(canonical_transcript)

            video.transcript_path = transcript_path

            db.commit()



        if not transcript_path or not os.path.exists(transcript_path):

            raise ValueError(f"Transcript not available for video #{video_id}. Transcription step required first.")



        from app.core.languages import TARGET_LANGUAGE_MAP, SOURCE_LANGUAGE_MAP

        from app.services import TranslationService, SubtitleService

        from app.models import TranscriptSegment, TranslationSegment

        from app.models.enums import JobStep



        with open(transcript_path, 'r', encoding='utf-8') as f:

            transcript_data = json.load(f)



        segments = transcript_data.get("segments", [])

        detected_lang = transcript_data.get("language", "en")



        lang_config = TARGET_LANGUAGE_MAP.get(target_lang_clean)

        if not lang_config:

            raise ValueError(f"Unsupported target language: {target_language}")



        nllb_tgt = lang_config["nllb"]

        nllb_src = SOURCE_LANGUAGE_MAP.get(detected_lang, "eng_Latn")



        config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

        trans_model = model or (config.translation_model if config and config.translation_model else "nllb_200_1.3b")



        from app.services.progress_broadcaster import publish_video_progress



        init_msg = f"Bắt đầu dịch {len(segments)} câu sang {target_lang_clean.upper()}..."

        self.update_state(

            state="PROCESSING",

            meta={"step": "translation", "progress": 1, "message": init_msg}

        )

        publish_video_progress(

            video_id=video_id,

            step="translation",

            progress=1,

            message=init_msg

        )



        def on_translate_progress(pct: int, current_count: int, total_count: int):

            msg = f"Đang dịch: {pct}% ({current_count}/{total_count} câu) sang {target_lang_clean.upper()}..."

            self.update_state(

                state="PROCESSING",

                meta={"step": "translation", "progress": pct, "message": msg}

            )

            publish_video_progress(

                video_id=video_id,

                step="translation",

                progress=pct,

                message=msg,

                meta={"current_count": current_count, "total_count": total_count}

            )

            try:

                job_service.update_job_status(job.id, JobStatus.PROCESSING, progress=pct, current_step=JobStep.TRANSLATION)

            except Exception:

                pass



        translation_service = TranslationService(model_name=trans_model)

        translated_segments = translation_service.translate_document(

            segments=segments,

            src_lang=nllb_src,

            tgt_lang=nllb_tgt,

            model=trans_model,

            progress_callback=on_translate_progress,

        )

        try:

            translation_service.unload_model()

        except Exception as e:

            logger.warning(f"Could not unload translation model: {e}")



        self.update_state(

            state="PROCESSING",

            meta={"step": "translation", "progress": 95, "message": "Đang lưu trữ dữ liệu bản dịch và phụ đề..."}

        )



        canonical_dir.mkdir(parents=True, exist_ok=True)

        translation_path = os.path.join(str(canonical_dir), f"translation_{target_lang_clean}.json")



        with open(translation_path, 'w', encoding='utf-8') as f:

            json.dump({

                "source_language": detected_lang,

                "target_language": target_lang_clean,

                "translation_model": trans_model,

                "segments": translated_segments

            }, f, indent=2, ensure_ascii=False)



        # Persist translated segments to DB

        try:

            t_segs = db.query(TranscriptSegment).filter(TranscriptSegment.video_id == video_id).order_by(TranscriptSegment.sequence).all()

            has_constituents = any("_constituent_indices" in s for s in translated_segments)

            if has_constituents and t_segs:

                for seg in translated_segments:

                    text_val = seg.get("translated_text", "")

                    for orig_idx in seg.get("_constituent_indices", []):

                        if orig_idx < len(t_segs):

                            t_seg_id = t_segs[orig_idx].id

                            existing_ts = db.query(TranslationSegment).filter(

                                TranslationSegment.transcript_segment_id == t_seg_id,

                                TranslationSegment.target_language == target_lang_clean

                            ).first()

                            if existing_ts:

                                existing_ts.translated_text = text_val

                                existing_ts.translation_model = trans_model

                                existing_ts.updated_at = datetime.utcnow()

                            else:

                                db.add(TranslationSegment(

                                    transcript_segment_id=t_seg_id,

                                    target_language=target_lang_clean,

                                    translated_text=text_val,

                                    translation_model=trans_model,

                                    created_at=datetime.utcnow(),

                                    updated_at=datetime.utcnow()

                                ))

            else:

                for idx, seg in enumerate(translated_segments):

                    if idx < len(t_segs):

                        t_seg_id = t_segs[idx].id

                        existing_ts = db.query(TranslationSegment).filter(

                            TranslationSegment.transcript_segment_id == t_seg_id,

                            TranslationSegment.target_language == target_lang_clean

                        ).first()

                        if existing_ts:

                            existing_ts.translated_text = seg.get("translated_text", "")

                            existing_ts.translation_model = trans_model

                            existing_ts.updated_at = datetime.utcnow()

                        else:

                            db.add(TranslationSegment(

                                transcript_segment_id=t_seg_id,

                                target_language=target_lang_clean,

                                translated_text=seg.get("translated_text", ""),

                                translation_model=trans_model,

                                created_at=datetime.utcnow(),

                                updated_at=datetime.utcnow()

                            ))

            db.flush()

        except Exception as dbe:

            logger.warning(f"Could not persist translation_segments to DB: {dbe}")



        # Pre-generate subtitles

        self.update_state(

            state="PROCESSING",

            meta={"step": "translation", "progress": 85, "message": "Generating subtitle files (ASS/SRT)..."}

        )

        try:

            from app.services.pipeline_steps import _load_subtitle_config

            sub_cfg = _load_subtitle_config(video_id, target_lang_clean, video=video, db=db)

            subtitle_service = SubtitleService()

            sub_paths = subtitle_service.save_all_subtitles(

                segments=translated_segments,

                base_dir=str(canonical_dir),

                language=target_lang_clean,

                text_key="translated_text",

                font_size=int(sub_cfg["font_size"]),

                position=sub_cfg["position"],

                font_name=sub_cfg["font_name"],

                primary_color=sub_cfg["primary_color"],

                outline_color=sub_cfg["outline_color"],

                max_lines=int(sub_cfg["max_lines"]),

                effect=sub_cfg["effect"],

                auto_split=True,

            )

            if sub_paths.get("ass"):

                video.subtitle_path = sub_paths["ass"]

            elif sub_paths.get("srt"):

                video.subtitle_path = sub_paths["srt"]

        except Exception as sub_err:

            logger.warning(f"Could not pre-generate subtitles on translation: {sub_err}")



        video.target_language = target_lang_clean

        if config:

            config.target_language = target_lang_clean

        video.current_step = "translation"

        video.progress = max(int(video.progress or 0), 60)

        db.commit()



        # Upload translation and subtitles artifacts to Object Storage

        try:

            from app.services.s3_service import storage_manager

            trans_file = canonical_dir / f"translation_{target_lang_clean}.json"

            if trans_file.exists():

                storage_manager.upload_file(str(trans_file), f"translations/{video_id}/translation_{target_lang_clean}.json", "application/json")

            if sub_paths.get("ass") and os.path.exists(sub_paths["ass"]):

                storage_manager.upload_file(sub_paths["ass"], f"subtitles/{video_id}/subtitles_{target_lang_clean}.ass", "text/plain")

            if sub_paths.get("srt") and os.path.exists(sub_paths["srt"]):

                storage_manager.upload_file(sub_paths["srt"], f"subtitles/{video_id}/subtitles_{target_lang_clean}.srt", "text/plain")

            logger.info(f"Uploaded translation and subtitle artifacts to Object Storage for video {video_id}")

        except Exception as s3_err:

            logger.warning(f"Could not upload translation/subtitles to Object Storage: {s3_err}")



        job_service.log_task(job.id, "translation", "success", f"Translated {len(translated_segments)} segments into {target_lang_clean}")



        # Index translated segments into FAISS Vector Search (Target Language)

        try:

            from app.services.faiss_vector_service import FaissVectorService

            vec_service = FaissVectorService(db=db)

            indexed_count = vec_service.index_video_segments(video_id=video_id)

            logger.info(f" [FAISS] Indexed {indexed_count} translated segments for Video #{video_id}")

        except Exception as faiss_err:

            logger.warning(f" [FAISS] Indexing failed for video #{video_id} on translation: {faiss_err}")



        # Finalize step job

        job_service.update_job_status(

            job.id,

            JobStatus.COMPLETED,

            progress=70,

            current_step=JobStep.TRANSLATION,

            is_full_pipeline=False

        )



        # Release Redis lock

        try:

            from app.core.config import REDIS_URL

            import redis

            r = redis.Redis.from_url(REDIS_URL)

            r.delete(f"lock:video:{video_id}:step:translate")

        except Exception:

            pass



        _send_task_notification(

            user_id=user_id,

            video_id=video_id,

            title=f"Dịch thuật hoàn tất ({target_lang_clean.upper()}) (Video #{video_id})",

            message=f"Đã dịch thành công {len(translated_segments)} câu sang tiếng {target_lang_clean.upper()}.",

            step="translation",

            status="completed",

            language=target_lang_clean,

            db=db,

        )



        return {

            "status": "completed",

            "video_id": video_id,

            "job_id": str(job.id),

            "step": "translation",

            "target_language": target_lang_clean,

            "total_segments": len(translated_segments),

            "message": "Translation step completed successfully"

        }

    except Exception as e:

        error_msg = str(e)

        logger.exception(f"task_translate_step failed for video {video_id}: {error_msg}")

        try:

            if job:

                job_service.update_job_status(job.id, JobStatus.FAILED, error_message=error_msg, is_full_pipeline=False)

        except Exception:

            pass

        try:

            from app.core.config import REDIS_URL

            import redis

            r = redis.Redis.from_url(REDIS_URL)

            r.delete(f"lock:video:{video_id}:step:translate")

        except Exception:

            pass



        _send_task_notification(

            user_id=user_id,

            video_id=video_id,

            title=f"Dịch thuật thất bại ({target_lang_clean.upper()}) (Video #{video_id})",

            message=f"Dịch video #{video_id} sang {target_lang_clean.upper()} thất bại: {error_msg[:120]}",

            step="translation",

            status="failed",

            error=error_msg,

            language=target_lang_clean,

            db=db,

        )



        raise





@celery_app.task(bind=True, base=PipelineTask, name="task_generate_tts_step",

                 max_retries=2, soft_time_limit=3600, time_limit=4200)

def task_generate_tts_step(

    self,

    video_id: int,

    user_id: int,

    language: str,

    speaker_id: Optional[int] = None,

    style: str = "neutral",

    speed: float = 1.0,

    job_id: Optional[str] = None,

    voice_id: Optional[str] = None,

    model: Optional[str] = None

):

    """Asynchronous Voice Synthesis (TTS) step in background worker."""

    db = self.db

    job = None

    lang_clean = language.lower().strip()

    try:

        job_service = JobService(db)

        if job_id:

            try:

                job_uuid = uuid.UUID(job_id) if isinstance(job_id, str) else job_id

                job = job_service.get_job(job_uuid)

            except Exception as e:

                logger.warning(f"Could not load job {job_id}: {e}")



        if not job:

            job = job_service.create_job(

                video_id=video_id,

                triggered_by=user_id,

                config={

                    "language": lang_clean,

                    "speaker_id": speaker_id,

                    "style": style,

                    "speed": speed,

                    "celery_task_id": self.request.id,

                    "mode": "single_step",

                    "step": "tts"

                },

                step="tts"

            )

        else:

            job_cfg = job.config_json or {}

            if isinstance(job_cfg, str):

                import json

                try:

                    job_cfg = json.loads(job_cfg)

                except Exception:

                    job_cfg = {}

            job_cfg["celery_task_id"] = self.request.id

            job_cfg["mode"] = "single_step"

            job_cfg["step"] = "tts"

            job.config_json = job_cfg

            job.status = JobStatus.PROCESSING.value

            job.current_step = "tts"

            db.commit()



        job_service.log_task(job.id, "tts", "running", f"Generating TTS speech for {lang_clean}...")

        self.update_state(

            state="PROCESSING",

            meta={"step": "tts", "progress": 10, "message": f"Locating translation files for {lang_clean}..."}

        )



        video = db.query(Video).filter(Video.id == video_id).first()

        if not video:

            raise ValueError(f"Video #{video_id} not found")



        from app.core.config import OUTPUT_DIR

        import json

        import subprocess

        import shutil

        from pathlib import Path

        from app.models.enums import JobStep



        # Find translation data

        canonical_dir = OUTPUT_DIR / f"transcript_{video_id}"

        translation_path = canonical_dir / f"translation_{lang_clean}.json"

        if not translation_path.exists() and video.transcript_path:

            alt_path = Path(os.path.dirname(video.transcript_path)) / f"translation_{lang_clean}.json"

            if alt_path.exists():

                translation_path = alt_path



        if not translation_path.exists():

            raise ValueError(f"Translation for language '{lang_clean}' not found. Run translation step first.")



        with open(translation_path, 'r', encoding='utf-8') as f:

            data = json.load(f)

            segments = data.get("segments", [])



        if not segments:

            raise ValueError("No segments found in translation.")



        # Vocal path for voice cloning

        vocal_path = video.extracted_vocal_path

        if not vocal_path or not os.path.exists(vocal_path):

            vocal_path = None



        from app.core.languages import TARGET_LANGUAGE_MAP

        from app.services import TTSAlignerService



        lang_config = TARGET_LANGUAGE_MAP.get(lang_clean)

        xtts_lang = lang_config["xtts"] if lang_config else "en"



        tts_service = TTSAlignerService()

        tts_dir = OUTPUT_DIR / f"tts_{video_id}"

        tts_dir.mkdir(parents=True, exist_ok=True)

        tts_path = tts_dir / f"tts_{lang_clean}.wav"



        config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

        from app.core.config import get_elevenlabs_voices

        known_eleven_ids = set(get_elevenlabs_voices().values())

        

        voice_id_str = voice_id or (str(speaker_id) if speaker_id is not None else None)

        if not voice_id_str and config and config.config_data:

            cd = config.config_data if isinstance(config.config_data, dict) else {}

            voice_id_str = cd.get("tts_dubbing", {}).get("voice_id")



        tts_model = model or (config.tts_model if config and config.tts_model else None)

        if not tts_model and config and config.config_data:

            cd = config.config_data if isinstance(config.config_data, dict) else {}

            tts_model = cd.get("tts_dubbing", {}).get("engine")



        if voice_id_str and (voice_id_str in known_eleven_ids or str(voice_id_str).startswith("eleven_")):

            tts_model = "elevenlabs"



        if not tts_model:

            tts_model = "xtts_v2"



        self.update_state(

            state="PROCESSING",

            meta={"step": "tts", "progress": 1, "message": f"Bắt đầu tổng hợp giọng nói cho {len(segments)} câu ({tts_model})..."}

        )



        from app.services.progress_broadcaster import publish_video_progress



        def on_tts_progress(pct: int, current_count: int, total_count: int):

            msg = f"Đang tạo giọng AI: {pct}% ({current_count}/{total_count} câu)..."

            self.update_state(

                state="PROCESSING",

                meta={"step": "tts", "progress": pct, "message": msg}

            )

            publish_video_progress(

                video_id=video_id,

                step="tts",

                progress=pct,

                message=msg,

                meta={"current_count": current_count, "total_count": total_count}

            )

            try:

                job_service.update_job_status(job.id, JobStatus.PROCESSING, progress=pct, current_step=JobStep.TTS_GENERATE)

            except Exception:

                pass



        tts_service.generate_tts_with_alignment(

            segments=segments,

            output_path=str(tts_path),

            temp_dir=str(tts_dir),

            vocal_path=vocal_path,

            tgt_lang=xtts_lang,

            video_id=video_id,

            voice_id=voice_id_str,

            model=tts_model,

            progress_callback=on_tts_progress

        )



        if not os.path.exists(tts_path):

            raise ValueError("TTS audio output file was not created.")



        file_size = os.path.getsize(tts_path)

        if file_size < 1024:

            raise ValueError(f"TTS audio file is corrupted or empty ({file_size} bytes).")



        if speed != 1.0:

            self.update_state(

                state="PROCESSING",

                meta={"step": "tts", "progress": 85, "message": f"Adjusting audio playback speed ({speed}x)..."}

            )

            temp_path = tts_dir / f"tts_{lang_clean}_temp.wav"

            try:

                subprocess.run([

                    "ffmpeg", "-y", "-i", str(tts_path),

                    "-filter:a", f"atempo={speed}",

                    str(temp_path)

                ], check=True, capture_output=True)

                shutil.move(str(temp_path), str(tts_path))

            except subprocess.CalledProcessError as e:

                logger.warning(f"Speed adjustment failed: {e.stderr}")



        video.dubbed_audio_path = str(tts_path)

        video.current_step = "dubbing"

        video.progress = max(int(video.progress or 0), 85)

        db.commit()



        # Upload dubbed audio to Object Storage for persistence

        try:

            from app.services.s3_service import storage_manager

            tts_s3_key = f"dubbing/{video_id}/dubbed_audio_{lang_clean}.wav"

            storage_manager.upload_file(str(tts_path), tts_s3_key, content_type="audio/wav")

            logger.info(f"Uploaded dubbed audio to Object Storage: {tts_s3_key}")

        except Exception as s3_err:

            logger.warning(f"Could not upload dubbed audio to Object Storage: {s3_err}")



        job_service.log_task(job.id, "tts", "success", f"Generated TTS audio ({os.path.getsize(tts_path)} bytes)")



        # Finalize step job

        job_service.update_job_status(

            job.id,

            JobStatus.COMPLETED,

            progress=85,

            current_step=JobStep.TTS_GENERATE,

            is_full_pipeline=False

        )



        # Release Redis lock

        try:

            from app.core.config import REDIS_URL

            import redis

            r = redis.Redis.from_url(REDIS_URL)

            r.delete(f"lock:video:{video_id}:step:tts")

        except Exception:

            pass



        _send_task_notification(

            user_id=user_id,

            video_id=video_id,

            title=f"Tổng hợp giọng nói hoàn tất ({lang_clean.upper()}) (Video #{video_id})",

            message=f"Đã tạo file âm thanh lồng tiếng chất lượng cao cho ngôn ngữ {lang_clean.upper()}.",

            step="tts",

            status="completed",

            language=lang_clean,

            db=db,

        )



        return {

            "status": "completed",

            "video_id": video_id,

            "job_id": str(job.id),

            "step": "tts",

            "language": lang_clean,

            "tts_path": str(tts_path),

            "file_size": os.path.getsize(tts_path),

            "message": "TTS step completed successfully"

        }

    except Exception as e:

        error_msg = str(e)

        logger.exception(f"task_generate_tts_step failed for video {video_id}: {error_msg}")

        try:

            if job:

                job_service.update_job_status(job.id, JobStatus.FAILED, error_message=error_msg, is_full_pipeline=False)

        except Exception:

            pass

        try:

            from app.core.config import REDIS_URL

            import redis

            r = redis.Redis.from_url(REDIS_URL)

            r.delete(f"lock:video:{video_id}:step:tts")

        except Exception:

            pass



        _send_task_notification(

            user_id=user_id,

            video_id=video_id,

            title=f"Tổng hợp giọng nói thất bại ({language.upper()}) (Video #{video_id})",

            message=f"Tạo âm thanh TTS cho video #{video_id} thất bại: {error_msg[:120]}",

            step="tts",

            status="failed",

            error=error_msg,

            language=language,

            db=db,

        )



        raise





@celery_app.task(bind=True, base=PipelineTask, name="task_dub_mux_step",

                 max_retries=2, soft_time_limit=3600, time_limit=4200)

def task_dub_mux_step(

    self,

    video_id: int,

    user_id: int,

    language: str,

    video_format: str = "mp4",

    quality: str = "1080p",

    burn_subtitles: bool = True,

    aspect_ratio: Optional[str] = None,

    job_id: Optional[str] = None,

    vocal_volume: Optional[float] = None,

    bgm_volume: Optional[float] = None,

    dub_volume: Optional[float] = None,

):

    """Asynchronous Dubbing & Muxing step in background worker."""

    db = self.db

    job = None

    lang_clean = language.lower().strip()

    try:

        job_service = JobService(db)

        if job_id:

            try:

                job_uuid = uuid.UUID(job_id) if isinstance(job_id, str) else job_id

                job = job_service.get_job(job_uuid)

            except Exception as e:

                logger.warning(f"Could not load job {job_id}: {e}")



        if not job:

            job = job_service.create_job(

                video_id=video_id,

                triggered_by=user_id,

                config={

                    "language": lang_clean,

                    "video_format": video_format,

                    "quality": quality,

                    "burn_subtitles": burn_subtitles,

                    "aspect_ratio": aspect_ratio,

                    "celery_task_id": self.request.id,

                    "mode": "single_step",

                    "step": "dub"

                },

                step="dub"

            )

        else:

            job_cfg = job.config_json or {}

            if isinstance(job_cfg, str):

                import json

                try:

                    job_cfg = json.loads(job_cfg)

                except Exception:

                    job_cfg = {}

            job_cfg["celery_task_id"] = self.request.id

            job_cfg["mode"] = "single_step"

            job_cfg["step"] = "dub"

            job.config_json = job_cfg

            job.status = JobStatus.PROCESSING.value

            job.current_step = "dub"

            db.commit()



        job_service.log_task(job.id, "dub_mux", "running", f"Muxing video with dubbed audio ({quality}, {video_format})...")

        self.update_state(

            state="PROCESSING",

            meta={"step": "dub", "progress": 15, "message": "Locating video, audio, and subtitle assets..."}

        )



        video = db.query(Video).filter(Video.id == video_id).first()

        if not video:

            raise ValueError(f"Video #{video_id} not found")



        from app.core.config import OUTPUT_DIR, UPLOAD_DIR

        from app.models.enums import JobStep, VideoStatus

        import json

        import tempfile

        from datetime import datetime

        from app.services import AudioService



        # Find original video file

        video_path = resolve_video_input_path(video, UPLOAD_DIR)

        if not video_path:

            raise ValueError(f"Original video file not found for video #{video_id}")



        # Check TTS audio (with S3 auto-sync fallback)

        tts_path = resolve_tts_audio_path(video_id, language, video.dubbed_audio_path)

        if not tts_path or not os.path.exists(tts_path):

            raise ValueError("TTS audio not found. Run TTS synthesis step first.")



        # Handle BGM (with S3 auto-sync fallback)

        bgm_path = resolve_bgm_audio_path(video_id, video.background_music_path)



        # Resolve subtitle (with S3 auto-sync fallback)

        resolved_sub_path = None

        cand_dir = OUTPUT_DIR / f"transcript_{video_id}"

        if burn_subtitles:

            resolved_sub_path = resolve_subtitle_path(video_id, lang_clean, video.subtitle_path)



            # Re-generate .ass with saved subtitle config to ensure user styles are applied

            if resolved_sub_path and cand_dir.exists():

                try:

                    from app.services.pipeline_steps import _load_subtitle_config

                    sub_cfg = _load_subtitle_config(video_id, lang_clean, video=video, db=db)

                    # Load translation segments to re-generate

                    trans_file = cand_dir / f"translation_{lang_clean}.json"

                    if trans_file.exists():

                        with open(trans_file, "r", encoding="utf-8") as tf:

                            trans_data = json.load(tf)

                            segments = trans_data.get("segments", [])

                        if segments:

                            sub_paths = SubtitleService.save_all_subtitles(

                                segments=segments,

                                base_dir=str(cand_dir),

                                language=lang_clean,

                                text_key="translated_text",

                                font_size=int(sub_cfg["font_size"]),

                                position=sub_cfg["position"],

                                font_name=sub_cfg["font_name"],

                                primary_color=sub_cfg["primary_color"],

                                outline_color=sub_cfg["outline_color"],

                                max_lines=int(sub_cfg["max_lines"]),

                                effect=sub_cfg["effect"],

                                auto_split=True,

                            )

                            if sub_paths.get("ass"):

                                resolved_sub_path = sub_paths["ass"]

                            logger.info(f" Re-generated subtitles with saved config: font_size={sub_cfg['font_size']}, font={sub_cfg['font_name']}, color={sub_cfg['primary_color']}")

                except Exception as regen_err:

                    logger.warning(f"Could not re-generate subtitles with saved config: {regen_err}")



        final_aspect_ratio = aspect_ratio

        snap = getattr(video, "snapshot_data", None) or {}

        if isinstance(snap, str):

            try:

                snap = json.loads(snap)

            except Exception:

                snap = {}



        if not final_aspect_ratio:

            sub_cfg = snap.get("subtitle_config", {})

            final_aspect_ratio = sub_cfg.get("aspect_ratio")



        # Resolve subtitle mask and overlay config

        v_cfg = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

        cfg_dict = v_cfg.config_data if v_cfg and v_cfg.config_data else {}

        if isinstance(cfg_dict, str):

            try:

                cfg_dict = json.loads(cfg_dict)

            except Exception:

                cfg_dict = {}

        export_mux_cfg = cfg_dict.get("export_muxing") or {}

        snap_export_mux = snap.get("export_muxing") or {}

        

        subtitle_mask = export_mux_cfg.get("subtitle_mask") or snap_export_mux.get("subtitle_mask") or snap.get("subtitle_mask")

        overlay_config = export_mux_cfg.get("overlay_config") or snap_export_mux.get("overlay_config") or snap.get("overlay_config")



        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        output_filename = f"dubbed_{lang_clean}_{quality}_{timestamp}_{uuid.uuid4().hex[:8]}.{video_format}"

        output_path = str(OUTPUT_DIR / output_filename)



        audio_service = AudioService()

        from app.services.progress_broadcaster import publish_video_progress



        last_dub_pct = -1



        def on_dub_progress(pct: int, msg: str):

            nonlocal last_dub_pct

            real_pct = max(1, min(99, pct))

            if real_pct != last_dub_pct:

                last_dub_pct = real_pct

                self.update_state(

                    state="PROCESSING",

                    meta={"step": "dub", "progress": real_pct, "message": msg}

                )

                publish_video_progress(

                    video_id=video_id,

                    step="dub",

                    progress=real_pct,

                    message=msg

                )

                try:

                    job_service.update_job_status(

                        job.id,

                        JobStatus.PROCESSING,

                        progress=real_pct,

                        current_step=JobStep.RENDER_VIDEO,

                        is_full_pipeline=False

                    )

                except Exception:

                    pass



        on_dub_progress(30, "Đang kết hợp phụ đề và hiệu ứng hình ảnh (FFmpeg)...")



        # Resolve original vocal path if vocal_volume > 0

        resolved_vocal_path = None

        raw_vocal_vol = (vocal_volume if vocal_volume is not None else 0.0) / 100.0

        raw_bgm_vol = (bgm_volume if bgm_volume is not None else 70.0) / 100.0

        raw_dub_vol = (dub_volume if dub_volume is not None else 100.0) / 100.0

        if raw_vocal_vol > 0.01:

            if video.extracted_vocal_path and os.path.exists(video.extracted_vocal_path):

                resolved_vocal_path = video.extracted_vocal_path

            else:

                audio_dir = OUTPUT_DIR / f"audio_{video_id}"

                if audio_dir.exists():

                    for root, _, files in os.walk(audio_dir):

                        for f in files:

                            if f in ("vocals.wav", "audio.wav"):

                                p = os.path.join(root, f)

                                if os.path.exists(p):

                                    resolved_vocal_path = p

                                    break



        with tempfile.TemporaryDirectory() as temp_dir:

            result = audio_service.mix_and_mux(

                video_path=video_path,

                tts_audio_path=tts_path,

                bgm_audio_path=bgm_path,

                final_output_path=output_path,

                temp_dir=temp_dir,

                video_id=video_id,

                language=lang_clean,

                quality=quality,

                generate_hls=False,

                subtitle_path=resolved_sub_path,

                burn_subtitles=burn_subtitles,

                aspect_ratio=final_aspect_ratio,

                subtitle_mask=subtitle_mask,

                overlay_config=overlay_config,

                original_vocal_path=resolved_vocal_path,

                vocal_volume=raw_vocal_vol,

                bgm_volume=raw_bgm_vol,

                dub_volume=raw_dub_vol,

                progress_callback=on_dub_progress,

            )



        on_dub_progress(80, "Lưu thông tin video và chuẩn bị tệp xuất bản...")



        s3_key = result.get("s3_key") if isinstance(result, dict) else None
        final_video_path = s3_key if s3_key else output_path

        video.output_path = final_video_path

        video.status = VideoStatus.COMPLETED.value

        video.current_step = "dub"

        video.progress = 100



        # Also register VideoRenderOutput for caching and download lookups (Upsert)

        try:

            from app.models import VideoRenderOutput

            file_size = os.path.getsize(output_path) if os.path.exists(output_path) else 0

            existing_vro = db.query(VideoRenderOutput).filter(

                VideoRenderOutput.video_id == video_id,

                VideoRenderOutput.target_language == lang_clean,

                VideoRenderOutput.resolution == quality.lower().strip(),

            ).first()

            if existing_vro:

                existing_vro.output_video_path = final_video_path

                existing_vro.format = video_format.lower().strip()

                existing_vro.dubbed_audio_path = video.dubbed_audio_path

                existing_vro.subtitle_path = video.subtitle_path

                existing_vro.file_size_bytes = file_size

                existing_vro.status = "completed"

            else:

                vro = VideoRenderOutput(

                    video_id=video_id,

                    target_language=lang_clean,

                    resolution=quality.lower().strip(),

                    format=video_format.lower().strip(),

                    dubbed_audio_path=video.dubbed_audio_path,

                    subtitle_path=video.subtitle_path,

                    output_video_path=final_video_path,

                    file_size_bytes=file_size,

                    status="completed",

                )

                db.add(vro)

        except Exception as vro_err:

            logger.warning(f"Could not record VideoRenderOutput: {vro_err}")



        # Upload final rendered video to Object Storage for multi-container durability

        try:

            on_dub_progress(90, "Tải bản video master lên Cloud Storage...")

            from app.services.s3_service import storage_manager

            render_s3_key = f"videos/{video_id}/dubbed_{lang_clean}_{quality}_{video_format}.{video_format}"

            content_type = "video/mp4" if video_format.lower() == "mp4" else "video/quicktime"

            storage_manager.upload_file(output_path, render_s3_key, content_type=content_type)

            logger.info(f"Uploaded rendered video to Object Storage: {render_s3_key}")

        except Exception as s3_err:

            logger.warning(f"Could not upload rendered video to Object Storage: {s3_err}")



        db.commit()



        job_service.log_task(job.id, "dub_mux", "success", f"Dubbed video rendered successfully: {output_filename}")



        # Finalize step job

        job_service.update_job_status(

            job.id,

            JobStatus.COMPLETED,

            progress=95,

            current_step=JobStep.RENDER_VIDEO,

            is_full_pipeline=False

        )



        publish_video_progress(

            video_id=video_id,

            step="dub",

            progress=100,

            message="Xuất video lồng tiếng thành công!",

            meta={"output_path": output_path, "status": "completed"}

        )



        # Release Redis lock

        try:

            from app.core.config import REDIS_URL

            import redis

            r = redis.Redis.from_url(REDIS_URL)

            r.delete(f"lock:video:{video_id}:step:dub")

        except Exception:

            pass



        _send_task_notification(

            user_id=user_id,

            video_id=video_id,

            title=f"Render video hoàn tất ({lang_clean.upper()}) (Video #{video_id})",

            message=f"Video lồng tiếng ({quality}, {video_format}) đã sẵn sàng để xem lại và tải về.",

            step="dub",

            status="completed",

            language=lang_clean,

            db=db,

        )



        return {

            "status": "completed",

            "video_id": video_id,

            "job_id": str(job.id),

            "step": "dub",

            "language": lang_clean,

            "output_path": output_path,

            "result": result,

            "message": "Dubbed video rendered successfully"

        }

    except Exception as e:

        error_msg = str(e)

        logger.exception(f"task_dub_mux_step failed for video {video_id}: {error_msg}")

        try:

            if job:

                job_service.update_job_status(job.id, JobStatus.FAILED, error_message=error_msg, is_full_pipeline=False)

        except Exception:

            pass

        try:

            from app.core.config import REDIS_URL

            import redis

            r = redis.Redis.from_url(REDIS_URL)

            r.delete(f"lock:video:{video_id}:step:dub")

        except Exception:

            pass



        _send_task_notification(

            user_id=user_id,

            video_id=video_id,

            title=f"Render video thất bại ({language.upper()}) (Video #{video_id})",

            message=f"Render video lồng tiếng cho video #{video_id} thất bại: {error_msg[:120]}",

            step="dub",

            status="failed",

            error=error_msg,

            language=language,

            db=db,

        )



        raise





@celery_app.task(bind=True, base=PipelineTask, name="task_generate_hls_stream",

                 max_retries=1, soft_time_limit=3600, time_limit=4200)

def task_generate_hls_stream(

    self,

    video_id: int,

    user_id: int,

    language: str = "vi",

    qualities: Optional[List[str]] = None,

    job_id: Optional[str] = None

):

    """

    Dedicated Celery task for Step 6 (Review & Export):

    Generates multi-bitrate HLS segments (240p, 360p, 720p, 1080p) and uploads to S3

    with continuous granular telemetry reporting (Step: 'export').

    """

    db = self.db

    job = None

    lang_clean = (language or "vi").lower().strip()

    qualities = qualities or ["240p", "360p", "720p", "1080p"]



    try:

        from app.services.job_service import JobService

        from app.models.enums import JobStep, JobStatus

        from app.services.progress_broadcaster import publish_video_progress

        from app.services.hls_service import process_video_to_hls



        job_service = JobService(db)

        if job_id:

            try:

                job_uuid = uuid.UUID(job_id) if isinstance(job_id, str) else job_id

                job = job_service.get_job(job_uuid)

            except Exception as e:

                logger.warning(f"Could not load job {job_id}: {e}")



        if not job:

            job = job_service.create_job(

                video_id=video_id,

                triggered_by=user_id,

                config={

                    "language": lang_clean,

                    "qualities": qualities,

                    "celery_task_id": self.request.id,

                    "mode": "single_step",

                    "step": "export"

                },

                step="export"

            )

        else:

            job_cfg = job.config_json or {}

            if isinstance(job_cfg, str):

                try:

                    job_cfg = json.loads(job_cfg)

                except Exception:

                    job_cfg = {}

            job_cfg["celery_task_id"] = self.request.id

            job_cfg["step"] = "export"

            job.config_json = job_cfg

            job.status = JobStatus.PROCESSING.value

            job.current_step = "export"

            db.commit()



        video = db.query(Video).filter(Video.id == video_id).first()

        if not video:

            raise ValueError(f"Video #{video_id} not found")



        # Find rendered output path or fallback to original path

        target_video_path = video.output_path

        if not target_video_path or not os.path.exists(target_video_path):

            target_video_path = video.original_path



        if not target_video_path or not os.path.exists(target_video_path):

            raise FileNotFoundError(f"Video file not found on disk for HLS processing: {target_video_path}")



        last_reported_pct = -1



        def on_hls_progress(pct: int, msg: str):

            nonlocal last_reported_pct

            real_pct = max(1, min(99, pct))

            if real_pct != last_reported_pct:

                last_reported_pct = real_pct

                self.update_state(

                    state="PROCESSING",

                    meta={"step": "export", "progress": real_pct, "message": msg}

                )

                publish_video_progress(

                    video_id=video_id,

                    step="export",

                    progress=real_pct,

                    message=msg

                )

                try:

                    job_service.update_job_status(

                        job.id,

                        JobStatus.PROCESSING,

                        progress=real_pct,

                        current_step=JobStep.HLS_CONVERT,

                        is_full_pipeline=False

                    )

                except Exception:

                    pass



        on_hls_progress(5, "Khởi tạo tiến trình mã hóa HLS đa luồng độ phân giải...")



        hls_result = process_video_to_hls(

            input_path=target_video_path,

            video_id=video_id,

            language=lang_clean,

            qualities=qualities,

            progress_callback=on_hls_progress

        )



        video.has_hls = True

        video.current_step = "export"

        db.commit()



        master_playlist = hls_result.get("master_playlist_s3")

        segment_count = hls_result.get("segment_count", 0)



        # Finalize step job

        job_service.update_job_status(

            job.id,

            JobStatus.COMPLETED,

            progress=100,

            current_step=JobStep.HLS_CONVERT,

            is_full_pipeline=False

        )



        publish_video_progress(

            video_id=video_id,

            step="export",

            progress=100,

            message="Tạo luồng phát trực tuyến HLS thành công!",

            meta={"master_playlist": master_playlist, "segment_count": segment_count}

        )



        # Release Redis lock

        try:

            from app.core.config import REDIS_URL

            import redis

            r = redis.Redis.from_url(REDIS_URL)

            r.delete(f"lock:video:{video_id}:step:export")

        except Exception:

            pass



        _send_task_notification(

            user_id=user_id,

            video_id=video_id,

            title=f"Tối ưu hóa phát trực tuyến HLS hoàn tất (Video #{video_id})",

            message=f"Đã xuất bản {segment_count} phân đoạn HLS đa độ phân giải ({', '.join(qualities)}).",

            step="export",

            status="completed",

            language=lang_clean,

            db=db,

        )



        return {

            "status": "completed",

            "video_id": video_id,

            "job_id": str(job.id),

            "step": "export",

            "master_playlist": master_playlist,

            "segment_count": segment_count,

            "message": "HLS streaming generation completed successfully"

        }

    except Exception as e:

        error_msg = str(e)

        logger.exception(f"task_generate_hls_stream failed for video {video_id}: {error_msg}")

        try:

            if job:

                job_service.update_job_status(job.id, JobStatus.FAILED, error_message=error_msg, is_full_pipeline=False)

        except Exception:

            pass

        try:

            from app.core.config import REDIS_URL

            import redis

            r = redis.Redis.from_url(REDIS_URL)

            r.delete(f"lock:video:{video_id}:step:export")

        except Exception:

            pass



        _send_task_notification(

            user_id=user_id,

            video_id=video_id,

            title=f"Mã hóa HLS thất bại (Video #{video_id})",

            message=f"Tạo luồng phát trực tuyến cho video #{video_id} thất bại: {error_msg[:120]}",

            step="export",

            status="failed",

            error=error_msg,

            language=lang_clean,

            db=db,

        )

        raise





@celery_app.task(name="check_task_status")

def check_task_status(task_id: str):

    """Check the status of a Celery task"""

    from celery.result import AsyncResult

    from app.tasks.celery_app import celery_app

    

    try:

        task = AsyncResult(task_id, app=celery_app)

        info = task.info if task.ready() else None

        device_info = info.get("device", "Unknown") if info and isinstance(info, dict) else "Unknown"

        

        return {

            "task_id": task_id,

            "state": task.state,

            "info": info,

            "ready": task.ready(),

            "successful": task.successful() if task.ready() else None,

            "failed": task.failed() if task.ready() else None,

            "device": device_info,

            "traceback": task.traceback if task.failed() and task.ready() else None

        }

    except Exception as e:

        return {

            "task_id": task_id,

            "state": "ERROR",

            "error": str(e)

        }





@celery_app.task(name="get_celery_worker_info")

def get_celery_worker_info():

    """Get information about the celery worker environment"""

    import platform

    import sys

    import torch

    

    cuda_available = torch.cuda.is_available()

    

    info = {

        "python_version": sys.version,

        "platform": platform.platform(),

        "cuda_available": cuda_available,

        "device": "GPU" if cuda_available else "CPU",

        "torch_version": torch.__version__,

    }

    

    if cuda_available:

        info.update({

            "gpu_count": torch.cuda.device_count(),

            "gpu_name": torch.cuda.get_device_name(0),

            "gpu_memory": f"{torch.cuda.get_device_properties(0).total_memory / 1e9:.1f}GB",

            "cuda_version": torch.version.cuda,

        })

    else:

        info.update({

            "cpu_count": os.cpu_count(),

            "cpu_cores": os.cpu_count(),

        })

    

    return info





@celery_app.task(name="clear_task_queue")

def clear_task_queue():

    """Clear all pending Celery tasks (for maintenance)"""

    from celery.result import AsyncResult

    from app.tasks.celery_app import celery_app

    

    i = celery_app.control.inspect()

    active = i.active() if i else None

    scheduled = i.scheduled() if i else None

    reserved = i.reserved() if i else None

    

    result = {

        "active": active,

        "scheduled": scheduled,

        "reserved": reserved,

        "cleared": []

    }

    

    if active:

        for worker, tasks in active.items():

            for task in tasks:

                task_id = task.get("id")

                if task_id:

                    AsyncResult(task_id, app=celery_app).revoke(terminate=True)

                    result["cleared"].append({

                        "task_id": task_id,

                        "worker": worker,

                        "name": task.get("name")

                    })

    

    return result





@celery_app.task(

    bind=True,

    base=PipelineTask,

    name="task_process_batch_job",

    soft_time_limit=14400,

    time_limit=18000

)

def task_process_batch_job(self, batch_id: str, user_id: int):

    """

    Sequential execution engine for batch video processing.

    Executes one video at a time to strictly prevent VRAM contention on RTX 4060.

    Sends an Omni-Channel Batch Digest Notification upon completion.

    """

    db = self.db

    logger.info(f" [BatchEngine] Starting batch processing job {batch_id} for user {user_id}")

    

    from app.services.batch_service import BatchService

    from app.core.database import get_connection

    import psycopg2.extras

    

    batch = BatchService.get_batch_job(batch_id)

    if not batch:

        logger.error(f"[BatchEngine] Batch {batch_id} not found.")

        return {"status": "failed", "error": "Batch not found"}

        

    project_id = batch.get("project_id")

    batch_name = batch.get("name") or f"Batch {batch_id[:8]}"

    items = batch.get("items", [])

    total_videos = len(items)

    snapshot = batch.get("config_snapshot") or {}

    

    # Update batch status to processing

    conn = get_connection()

    try:

        with conn.cursor() as cur:

            cur.execute(

                """

                UPDATE batch_jobs

                SET status = 'processing', started_at = NOW(), updated_at = NOW()

                WHERE id = %s;

                """,

                (batch_id,),

            )

            conn.commit()

    finally:

        conn.close()

        

    self.update_state(

        state="PROCESSING",

        meta={

            "batch_id": batch_id,

            "status": "processing",

            "completed": 0,

            "failed": 0,

            "total": total_videos,

            "progress": 0

        }

    )

    

    completed_count = 0

    failed_count = 0

    is_cancelled = False

    

    for idx, item in enumerate(items):

        item_id = item["id"]

        video_id = item["video_id"]

        

        # Check cancellation before starting each video

        conn = get_connection()

        try:

            with conn.cursor() as cur:

                cur.execute("SELECT status FROM batch_jobs WHERE id = %s;", (batch_id,))

                current_batch_status = cur.fetchone()

                if current_batch_status and current_batch_status[0] == 'cancelled':

                    is_cancelled = True

                    break

        finally:

            conn.close()

            

        logger.info(f" [BatchEngine] Processing item {idx+1}/{total_videos}: video {video_id} (batch {batch_id})")

        

        # Mark item as processing

        conn = get_connection()

        try:

            with conn.cursor() as cur:

                cur.execute(

                    """

                    UPDATE batch_job_items

                    SET status = 'processing', started_at = NOW(), updated_at = NOW()

                    WHERE id = %s;

                    """,

                    (item_id,),

                )

                conn.commit()

        finally:

            conn.close()

            

        try:

            # 1. Update or create VideoPipelineConfig for this video using config_snapshot & 6-layer config_data

            cfg_data = snapshot.get("config_data") or {}

            if isinstance(cfg_data, str):

                try:

                    cfg_data = json.loads(cfg_data)

                except Exception:

                    cfg_data = {}



            audio_sep = cfg_data.get("audio_separation", {})

            transcription = cfg_data.get("transcription", {})

            translation = cfg_data.get("translation", {})

            tts = cfg_data.get("tts_dubbing", {})

            subtitles = cfg_data.get("subtitles", {})

            export_mux = cfg_data.get("export_muxing", {})



            target_lang = translation.get("target_language") or snapshot.get("target_language", "vi")

            source_lang = snapshot.get("source_language", "auto")

            stt_model = transcription.get("model_size") or snapshot.get("stt_model", "whisper_medium")

            enable_diarization = transcription.get("diarization", snapshot.get("enable_diarization", True))

            translation_model = translation.get("model_name") or snapshot.get("translation_model", "nllb_200_1.3b")

            tts_model = tts.get("engine") or snapshot.get("tts_model", "coqui_xtts_v2")

            voice_speed = float(tts.get("speed_rate", snapshot.get("voice_speed", 1.0)))



            v_cfg = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

            if not v_cfg:

                v_cfg = VideoPipelineConfig(

                    video_id=video_id,

                    target_language=target_lang,

                    source_language=source_lang,

                    stt_model=stt_model,

                    diarization_model="pyannote_3.1" if enable_diarization else None,

                    translation_model=translation_model,

                    tts_model=tts_model,

                    voice_speed=voice_speed,

                    auto_generate_subtitles=bool(subtitles.get("burn_mode") != "none") if "burn_mode" in subtitles else True,

                    auto_generate_dubbing=(tts_model != "none"),

                    enable_noise_reduction=bool(snapshot.get("enable_noise_reduction", False)),

                    enable_audio_normalization=bool(snapshot.get("enable_audio_normalization", True)),

                    enable_vocal_isolation=bool(snapshot.get("enable_vocal_isolation", False)),

                    enable_filler_word_removal=bool(transcription.get("filter_fillers", snapshot.get("enable_filler_word_removal", False))),

                )

                db.add(v_cfg)

                db.commit()

            else:

                v_cfg.target_language = target_lang

                v_cfg.source_language = source_lang

                v_cfg.stt_model = stt_model

                v_cfg.diarization_model = "pyannote_3.1" if enable_diarization else None

                v_cfg.translation_model = translation_model

                v_cfg.tts_model = tts_model

                v_cfg.auto_generate_dubbing = (tts_model != "none")

                v_cfg.voice_speed = voice_speed

                if "burn_mode" in subtitles:

                    v_cfg.auto_generate_subtitles = (subtitles.get("burn_mode") != "none")

                if "filter_fillers" in transcription:

                    v_cfg.enable_filler_word_removal = bool(transcription["filter_fillers"])

                db.commit()



            # 2. Create pipeline job for tracking

            job_service = JobService(db)

            job = job_service.create_job(

                video_id=video_id,

                triggered_by=user_id,

                config={

                    "target_language": v_cfg.target_language,

                    "source_language": v_cfg.source_language,

                    "batch_id": batch_id,

                    "batch_item_id": item_id,

                    "celery_task_id": self.request.id,

                    "config_data": cfg_data,

                    "subtitle_style": subtitles.get("style", {}),

                    "export_muxing": export_mux,

                    "audio_separation": audio_sep,

                    "tts_dubbing": tts,

                }

            )



            # Link job_id to batch_job_items

            conn = get_connection()

            try:

                with conn.cursor() as cur:

                    cur.execute(

                        "UPDATE batch_job_items SET job_id = %s WHERE id = %s;",

                        (str(job.id), item_id),

                    )

                    conn.commit()

            finally:

                conn.close()



            # 3. Build & Dispatch distributed Celery chain across specialized worker queues:

            # (queue_media -> queue_stt -> queue_translate -> queue_tts -> queue_media -> queue_pipeline)

            workflow = create_distributed_video_pipeline_chain(

                video_id=video_id,

                user_id=user_id,

                job_id=str(job.id),

                target_lang=target_lang,

                enable_diarization=enable_diarization,

                stt_model=stt_model,

                translation_model=translation_model,

                tts_model=tts_model,

                voice_speed=voice_speed,

                burn_subtitles=bool(subtitles.get("burn_mode") != "none") if "burn_mode" in subtitles else True,

                batch_id=batch_id,

                batch_item_id=item_id,

            )



            chain_async_result = workflow.apply_async()

            logger.info(

                f"[BatchEngine] Item {idx+1}/{total_videos} (video {video_id}) dispatched to Celery chain {chain_async_result.id}"

            )



        except Exception as item_err:

            failed_count += 1

            err_msg = str(item_err)

            logger.error(f"[BatchEngine] Item {idx+1}/{total_videos} (video {video_id}) failed: {err_msg}", exc_info=True)

            conn = get_connection()

            try:

                with conn.cursor() as cur:

                    cur.execute(

                        """

                        UPDATE batch_job_items

                        SET status = 'failed', error_message = %s, finished_at = NOW(), updated_at = NOW()

                        WHERE id = %s;

                        """,

                        (err_msg[:500], item_id),

                    )

                    cur.execute(

                        """

                        UPDATE batch_jobs

                        SET failed_videos = %s, updated_at = NOW()

                        WHERE id = %s;

                        """,

                        (failed_count, batch_id),

                    )

                    conn.commit()

            finally:

                conn.close()



        # Update batch progress in Celery state using real-time item status

        conn = get_connection()

        try:

            with conn.cursor() as cur:

                cur.execute("SELECT COALESCE(AVG(progress), 0) FROM batch_job_items WHERE batch_id = %s;", (batch_id,))

                row = cur.fetchone()

                curr_progress = round(float(row[0])) if row else 0

        except Exception:

            curr_progress = 0

        finally:

            conn.close()



        self.update_state(

            state="PROCESSING",

            meta={

                "batch_id": batch_id,

                "completed": completed_count,

                "failed": failed_count,

                "total": total_videos,

                "progress": curr_progress

            }

        )



    # If all items failed during dispatch

    if failed_count == total_videos and total_videos > 0:

        final_status = "failed"

        conn = get_connection()

        try:

            with conn.cursor() as cur:

                cur.execute(

                    """

                    UPDATE batch_jobs

                    SET status = %s, finished_at = NOW(), updated_at = NOW(),

                        completed_videos = 0, failed_videos = %s

                    WHERE id = %s;

                    """,

                    (final_status, failed_count, batch_id),

                )

                conn.commit()

        finally:

            conn.close()

        logger.info(f"[BatchEngine] Batch {batch_id} all items failed dispatch.")

    else:

        logger.info(f"[BatchEngine] All {total_videos} items for batch {batch_id} successfully dispatched to Celery queues.")



    return {

        "status": "dispatched",

        "batch_id": batch_id,

        "total_dispatched": total_videos,

        "failed_dispatches": failed_count,

        "message": f"Successfully dispatched {total_videos - failed_count}/{total_videos} video chains across Celery queues",

    }









# ============================================================================

# PERIODIC MAINTENANCE TASKS (Kích hoạt tự động bởi Celery Beat)

# ============================================================================



@celery_app.task(bind=True, base=PipelineTask, name="periodic_clean_temp_files")

def periodic_clean_temp_files(self, max_age_hours: int = 12):

    """

    Periodically clean up temporary upload/output files older than max_age_hours.

    Prevents storage bloat from aborted runs and chunked transfers.

    """

    import time

    from pathlib import Path

    from app.core.config import UPLOAD_DIR, OUTPUT_DIR



    logger.info(f" [CeleryBeat] Starting periodic temp files cleanup (older than {max_age_hours}h)...")

    cutoff_time = time.time() - (max_age_hours * 3600)

    cleaned_count = 0

    cleaned_bytes = 0



    # Scan and remove temporary files in UPLOAD_DIR (e.g. temp_*)

    for temp_pattern in ["temp_*", "*.part", "*.tmp"]:

        for file_path in UPLOAD_DIR.glob(temp_pattern):

            try:

                if file_path.is_file() and file_path.stat().st_mtime < cutoff_time:

                    size = file_path.stat().st_size

                    file_path.unlink()

                    cleaned_count += 1

                    cleaned_bytes += size

            except Exception as e:

                logger.warning(f"Could not remove temp file {file_path}: {e}")



    # Scan and clean dangling temp directories in OUTPUT_DIR

    for dir_pattern in ["tmp_*", "temp_*"]:

        for dir_path in OUTPUT_DIR.glob(dir_pattern):

            try:

                if dir_path.is_dir() and dir_path.stat().st_mtime < cutoff_time:

                    import shutil

                    shutil.rmtree(dir_path, ignore_errors=True)

                    cleaned_count += 1

            except Exception as e:

                logger.warning(f"Could not remove temp dir {dir_path}: {e}")



    logger.info(f" [CeleryBeat] Temp cleanup finished: removed {cleaned_count} items (~{cleaned_bytes / (1024*1024):.2f} MB)")

    return {"cleaned_items": cleaned_count, "cleaned_bytes": cleaned_bytes}





@celery_app.task(bind=True, base=PipelineTask, name="periodic_cleanup_stale_jobs")

def periodic_cleanup_stale_jobs(self, timeout_minutes: int = 60):

    """

    Detect and fail jobs that have been stuck in 'processing' status for too long

    without updating (likely worker restart, crash, or ungraceful shutdown).

    """

    from datetime import datetime, timedelta

    from app.models import PipelineJob, Video

    from app.models.enums import JobStatus, VideoStatus



    db = self.db

    logger.info(f" [CeleryBeat] Checking for stale processing jobs (> {timeout_minutes}m)...")

    stale_threshold = datetime.utcnow() - timedelta(minutes=timeout_minutes)



    stale_jobs = db.query(PipelineJob).filter(

        PipelineJob.status == JobStatus.PROCESSING.value,

        PipelineJob.updated_at < stale_threshold

    ).all()



    recovered_count = 0

    for job in stale_jobs:

        try:

            logger.warning(f" [CeleryBeat] Marking stale job #{job.id} (Video #{job.video_id}) as FAILED (exceeded {timeout_minutes}m)")

            job.status = JobStatus.FAILED.value

            job.error_message = f"Job timed out or worker disconnected after {timeout_minutes} minutes of inactivity"

            job.updated_at = datetime.utcnow()



            # Mark associated video if stuck in processing

            if job.video_id:

                video = db.query(Video).filter(Video.id == job.video_id).first()

                if video and video.status == VideoStatus.PROCESSING.value:

                    video.status = VideoStatus.FAILED.value

                    video.updated_at = datetime.utcnow()



            recovered_count += 1

        except Exception as e:

            logger.warning(f"Could not recover stale job {job.id}: {e}")



    if recovered_count > 0:

        db.commit()



    logger.info(f" [CeleryBeat] Stale jobs check completed: recovered {recovered_count} stuck jobs")

    return {"stale_jobs_recovered": recovered_count}



