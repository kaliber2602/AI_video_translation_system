# app/api/video_routes.py - CLEANED with authentication

import os
import re
import asyncio
import shutil
import subprocess
import uuid
import math
import urllib.parse
from pathlib import Path

from datetime import datetime

from typing import Optional, List, Dict, Any

from pydantic import BaseModel

from fastapi import APIRouter, File, HTTPException, Query, UploadFile, Depends, status, Body, Response, BackgroundTasks, Request

from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse

from starlette.concurrency import run_in_threadpool

import logging

import json

try:

    import boto3

    from botocore.exceptions import ClientError

    from botocore.config import Config as BotoConfig

except Exception:

    boto3 = None

    ClientError = Exception

    BotoConfig = None

from app.core.config import OUTPUT_DIR, UPLOAD_DIR, AWS_S3_BUCKET, AWS_REGION, S3_ENDPOINT_URL

from app.core.database import get_db, DatabaseSession, desc, Session

from app.core.security import get_user_id_from_token

from app.models import Video, VideoPipelineConfig, PipelineJob, PipelineTaskLog, SpeakerProfile, Project, ProjectFolder, TranscriptSegment, VideoRenderOutput

from app.models.enums import JobStatus, VideoStatus

from app.services import (

    JobService,

    AudioService,

    STTService,

    TranslationService,

    TTSAlignerService,

    SubtitleService,

    VideoService,

    ExportService,

)

from app.services.subscription_service import (

    validate_upload_quota,

    get_user_effective_quota,

    deduct_user_credits,

    refund_user_credits,

    deduct_user_words,

    refund_user_words,

    get_model_word_multiplier,

    validate_model_access,

)

from app.core.tokenizer import TokenizerService

from app.schemas.video import (

    VideoUploadResponse,

    VideoUpdateRequest,

    VideoSnapshotRequest,

    StartProcessingResponse,

    JobStatusResponse,

    JobCancelResponse,

    VideoListItem,

    VideoDetailResponse,

    PlaybackInfoResponse,

    ProcessingStatusResponse,

    VideoChapterResponse,

    VideoDocumentResponse,

    ThumbnailCaptureRequest,

)

from app.services.video_understanding_service import VideoUnderstandingService

from fastapi.responses import JSONResponse





class VideoChatRequest(BaseModel):

    model_config = {"protected_namespaces": ()}

    message: str

    chat_history: Optional[List[Dict[str, str]]] = None

    model_name: Optional[str] = None

    tone: Optional[str] = None



class VideoExplainTermRequest(BaseModel):

    model_config = {"protected_namespaces": ()}

    term: str

    timestamp: Optional[float] = None






# Import Celery task

from app.tasks.video_tasks import (

    process_video_pipeline,

    check_task_status,

    task_transcribe_step,

    task_translate_step,

    task_generate_tts_step,

    task_dub_mux_step,

    resolve_video_input_path,

    resolve_tts_audio_path,

    resolve_bgm_audio_path,

    resolve_subtitle_path,

)



logger = logging.getLogger("app.api.video_routes")



router = APIRouter(prefix="/videos", tags=["videos"])

bearer_scheme = HTTPBearer(auto_error=False)



# Initialize S3 storage manager for Production (AWS S3 Primary + MinIO Fallback)

from app.services.s3_service import (

    storage_manager,

    delete_prefix,

    delete_file,

    upload_file as s3_upload_file,

    download_file as s3_download_file,

)

s3_client = storage_manager._primary_client or storage_manager._fallback_client

S3_PUBLIC_URL = os.getenv("S3_PUBLIC_URL", "http://localhost:9000")





def generate_browser_presigned_url(params: dict, expires_in: int = 3600) -> str:

    """Generate a presigned S3/MinIO URL with automatic circuit breaker failover."""

    s3_key = params.get("Key", "")

    disposition = params.get("ResponseContentDisposition")

    content_type = params.get("ResponseContentType")

    url = storage_manager.generate_presigned_url(

        s3_key=s3_key,

        expires_in=expires_in,

        response_content_disposition=disposition,

        response_content_type=content_type,

    )

    return url or ""





def check_user_project_access(

    project_id: int,

    user_id: int,

    db: Session,

    required_role: str = "viewer",

) -> tuple[bool, Optional[Project]]:

    """

    Verifies if a user has access to a project:

    Checks if user is owner (owner_id == user_id).

    """

    project = db.query(Project).filter(

        Project.id == project_id,

        Project.deleted_at.is_(None),

    ).first()

    if not project:

        return False, None



    if project.owner_id == user_id:

        return True, project



    return False, None





def get_video_with_access(

    video_id: int,

    user_id: int,

    db: Session,

    required_role: str = "viewer",

) -> tuple[Video, Project]:

    """Retrieve video and verify user project access permissions."""

    video = db.query(Video).filter(Video.id == video_id, Video.deleted_at.is_(None)).first()

    if not video:

        raise HTTPException(status_code=404, detail="Video not found")

    has_access, project = check_user_project_access(video.project_id, user_id, db, required_role)

    if not has_access:

        raise HTTPException(status_code=403, detail="You don't have access to this video")

    return video, project







# ============================================================

# AUTH DEPENDENCY

# ============================================================



def get_current_user_id(

    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),

    token: Optional[str] = Query(None, description="Optional access token for direct media streaming"),

) -> int:

    """Extract user ID from JWT token via Authorization header or query parameter."""

    raw_token = credentials.credentials if credentials else token

    if not raw_token:

        raise HTTPException(

            status_code=status.HTTP_401_UNAUTHORIZED,

            detail="Not authenticated",

            headers={"WWW-Authenticate": "Bearer"},

        )

    try:

        return get_user_id_from_token(raw_token, "access")

    except ValueError as exc:

        raise HTTPException(

            status_code=status.HTTP_401_UNAUTHORIZED,

            detail="Invalid or expired access token.",

            headers={"WWW-Authenticate": "Bearer"},

        ) from exc





# ============================================================

# VIDEO UPLOAD & MANAGEMENT

# ============================================================



@router.get("/status", response_model=ProcessingStatusResponse)

async def processing_status():

    return ProcessingStatusResponse(status="ready", message="Video processing pipeline is available.")





@router.get("/languages")

async def get_supported_languages():

    """Return the list of supported source and target languages."""

    from app.core.languages import SUPPORTED_LANGUAGES

    return {"languages": SUPPORTED_LANGUAGES}





@router.get("/elevenlabs/voices")

async def get_elevenlabs_voices_list():

    """Return dictionary of available ElevenLabs voices with valid preview audio URLs."""

    from app.core.config import get_elevenlabs_voices

    voices_dict = get_elevenlabs_voices()

    result = []

    for name, voice_id in voices_dict.items():

        result.append({

            "id": voice_id,

            "name": name,

            "sample_url": f"/api/videos/elevenlabs/voices/{voice_id}/sample"

        })

    return {"voices": result}





@router.get("/elevenlabs/voices/{voice_id}/sample")

async def get_elevenlabs_voice_sample(

    voice_id: str,

):

    """Proxy or serve verified sample audio for an ElevenLabs voice."""

    sample_cache_dir = OUTPUT_DIR / "elevenlabs_samples"

    sample_cache_dir.mkdir(parents=True, exist_ok=True)

    local_sample_file = sample_cache_dir / f"{voice_id}.mp3"



    if local_sample_file.exists() and local_sample_file.stat().st_size > 1024:

        return FileResponse(

            str(local_sample_file),

            media_type="audio/mpeg",

            filename=f"eleven_{voice_id}.mp3",

            headers={"Content-Disposition": f"inline; filename=eleven_{voice_id}.mp3"}

        )



    # 1. Fetch official sample URL from public ElevenLabs voice catalog

    try:

        import urllib.request

        with urllib.request.urlopen("https://api.elevenlabs.io/v1/voices", timeout=10) as resp:

            data = json.loads(resp.read().decode("utf-8"))

            for v in data.get("voices", []):

                if v.get("voice_id") == voice_id and v.get("preview_url"):

                    preview_url = v["preview_url"]

                    req = urllib.request.Request(preview_url, headers={"User-Agent": "Mozilla/5.0"})

                    with urllib.request.urlopen(req, timeout=15) as audio_resp:

                        content = audio_resp.read()

                        if len(content) > 1024:

                            with open(local_sample_file, "wb") as f:

                                f.write(content)

                            return FileResponse(

                                str(local_sample_file),

                                media_type="audio/mpeg",

                                filename=f"eleven_{voice_id}.mp3",

                                headers={"Content-Disposition": f"inline; filename=eleven_{voice_id}.mp3"}

                            )

    except Exception as fetch_err:

        logger.warning(f"Could not fetch public sample for ElevenLabs voice {voice_id}: {fetch_err}")



    # Fallback to predefined verified CDN samples

    known_samples = {

        "21m00Tcm4TlvDq8ikWAM": "https://storage.googleapis.com/eleven-public-prod/premade/voices/CwhRBWXzGAHq8TQ4Fs17/58ee3ff5-f6f2-4628-93b8-e38eb31806b0.mp3",

        "AZnzlk1XvdvUeBnXmlld": "https://storage.googleapis.com/eleven-public-prod/premade/voices/EXAVITQu4vr4xnSDxMaL/01a3e33c-6e99-4ee7-8543-ff2216a32186.mp3",

        "ErXwobaYiN019PkySvjV": "https://storage.googleapis.com/eleven-public-prod/premade/voices/N2lVS1w4EtoT3dr4eOWO/ac833bd8-ffda-4938-9ebc-b0f99ca25481.mp3",

        "pNInz6obpgDQGcFmaJgB": "https://storage.googleapis.com/eleven-public-prod/premade/voices/pNInz6obpgDQGcFmaJgB/d6905d7a-dd26-4187-bfff-1bd3a5ea7cac.mp3",

        "JBFqnCBsd6RMkjVDRZzb": "https://storage.googleapis.com/eleven-public-prod/premade/voices/JBFqnCBsd6RMkjVDRZzb/e6206d1a-0721-4787-acbc-64c6fe703c32.mp3",

        "EXAVITQu4vr4xnSDxMaL": "https://storage.googleapis.com/eleven-public-prod/premade/voices/EXAVITQu4vr4xnSDxMaL/01a3e33c-6e99-4ee7-8543-ff2216a32186.mp3",

        "Xb7hH8MSUJpSbSDYk0k2": "https://storage.googleapis.com/eleven-public-prod/premade/voices/Xb7hH8MSUJpSbSDYk0k2/d1079831-45fb-419a-9190-aa5477d43030.mp3",

    }

    if voice_id in known_samples:

        try:

            import urllib.request

            req = urllib.request.Request(known_samples[voice_id], headers={"User-Agent": "Mozilla/5.0"})

            with urllib.request.urlopen(req, timeout=15) as audio_resp:

                content = audio_resp.read()

                if len(content) > 1024:

                    with open(local_sample_file, "wb") as f:

                        f.write(content)

                    return FileResponse(

                        str(local_sample_file),

                        media_type="audio/mpeg",

                        filename=f"eleven_{voice_id}.mp3",

                        headers={"Content-Disposition": f"inline; filename=eleven_{voice_id}.mp3"}

                    )

        except Exception:

            pass



    raise HTTPException(404, f"Sample audio for voice {voice_id} not available")





@router.get("/edge/voices")

async def get_edge_voices_list(language: Optional[str] = Query(None)):

    """Return verified Neural voices for Microsoft Edge-TTS."""

    voices_catalog = [

        {"id": "vi-VN-HoaiMyNeural", "name": "Hoài My (Nữ Việt Nam - Chuẩn)", "lang": "vi"},

        {"id": "vi-VN-NamMinhNeural", "name": "Nam Minh (Nam Việt Nam - Chuẩn)", "lang": "vi"},

        {"id": "en-US-JennyNeural", "name": "Jenny (Nữ Mỹ - Tự nhiên)", "lang": "en"},

        {"id": "en-US-GuyNeural", "name": "Guy (Nam Mỹ - Trầm ấm)", "lang": "en"},

        {"id": "ja-JP-NanamiNeural", "name": "Nanami (Nữ Nhật Bản)", "lang": "ja"},

        {"id": "ko-KR-SunHiNeural", "name": "SunHi (Nữ Hàn Quốc)", "lang": "ko"},

        {"id": "zh-CN-XiaoxiaoNeural", "name": "Xiaoxiao (Nữ Trung Quốc)", "lang": "zh"},

        {"id": "fr-FR-DeniseNeural", "name": "Denise (Nữ Pháp)", "lang": "fr"},

    ]

    if language:

        clean = language.lower().split("-")[0].split("_")[0]

        filtered = [v for v in voices_catalog if v["lang"] == clean]

        if filtered:

            return {"voices": filtered}

    return {"voices": voices_catalog}





@router.get("/edge/voices/{voice_id}/sample")

async def get_edge_voice_sample(voice_id: str):

    """Generate or serve cached sample audio for Edge-TTS voice."""

    sample_cache_dir = OUTPUT_DIR / "edge_samples"

    sample_cache_dir.mkdir(parents=True, exist_ok=True)

    local_sample_file = sample_cache_dir / f"{voice_id}.mp3"



    if local_sample_file.exists() and local_sample_file.stat().st_size > 500:

        return FileResponse(

            str(local_sample_file),

            media_type="audio/mpeg",

            filename=f"edge_{voice_id}.mp3",

            headers={"Content-Disposition": f"inline; filename=edge_{voice_id}.mp3"}

        )



    try:

        import edge_tts

        text_samples = {

            "vi": "Xin chào, đây là giọng đọc thử nghiệm chất lượng cao từ Microsoft Edge Neural.",

            "en": "Hello, this is a high quality neural voice sample from Microsoft Edge.",

            "ja": "こんにちは、これは高品質な音声合成のサンプルです。",

            "ko": "안녕하세요, 이것은 고품질 음성 샘플입니다.",

            "zh": "你好，这是微软高质量神经网络语音样本。",

            "fr": "Bonjour, ceci est un échantillon vocal de haute qualité.",

        }

        lang_key = voice_id.split("-")[0].lower() if "-" in voice_id else "vi"

        sample_text = text_samples.get(lang_key, text_samples["vi"])



        comm = edge_tts.Communicate(sample_text, voice_id)

        await comm.save(str(local_sample_file))



        if local_sample_file.exists() and local_sample_file.stat().st_size > 500:

            return FileResponse(

                str(local_sample_file),

                media_type="audio/mpeg",

                filename=f"edge_{voice_id}.mp3",

                headers={"Content-Disposition": f"inline; filename=edge_{voice_id}.mp3"}

            )

    except Exception as err:

        logger.warning(f"Failed to generate Edge-TTS sample for {voice_id}: {err}")



    raise HTTPException(404, f"Sample audio for Edge voice {voice_id} could not be generated")







@router.post("/upload", response_model=VideoUploadResponse)

async def upload_video(

    file: UploadFile = File(...),

    target_language: str = Query("vi", description="Target language for translation"),

    project_id: Optional[int] = Query(None, description="Project ID to associate with"),

    folder_id: Optional[int] = Query(None, description="Folder ID within the project"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Upload a video for processing with quota validation."""

    valid_extensions = {'.mp4', '.mov', '.avi', '.mkv', '.webm', '.mpg', '.mpeg'}

    ext = os.path.splitext(file.filename)[1].lower()

    if ext not in valid_extensions:

        raise HTTPException(400, f"Invalid format. Supported: {', '.join(valid_extensions)}")

    

    file.file.seek(0, 2)

    file_size = file.file.tell()

    file.file.seek(0)

    if file_size > 2 * 1024 * 1024 * 1024:

        raise HTTPException(400, "File size exceeds 2GB limit")

    

    # Enforce storage quota upfront before writing file

    validate_upload_quota(user_id=user_id, incoming_bytes=file_size, db=db)

    

    # Handle project

    if project_id is None:

        default_project = db.query(Project).filter(

            Project.owner_id == user_id,

            Project.name == "Default Project"

        ).first()

        if default_project:

            project_id = default_project.id

        else:

            new_project = Project(

                owner_id=user_id,

                name="Default Project",

                status="active",

                created_at=datetime.utcnow(),

                updated_at=datetime.utcnow()

            )

            db.add(new_project)

            db.flush()

            project_id = new_project.id

    else:

        has_access, project = check_user_project_access(project_id, user_id, db, required_role="editor")

        if not project:

            raise HTTPException(404, f"Project with ID {project_id} not found")

        if not has_access:

            raise HTTPException(403, "You don't have access to this project")

            

    # Handle folder validation if specified

    if folder_id is not None:

        folder = db.query(ProjectFolder).filter(

            ProjectFolder.id == folder_id,

            ProjectFolder.project_id == project_id

        ).first()

        if not folder:

            raise HTTPException(404, f"Folder with ID {folder_id} not found in this project")

    

    # Get video info

    temp_path = UPLOAD_DIR / f"temp_{uuid.uuid4().hex[:8]}_{file.filename}"

    with open(temp_path, "wb") as buffer:

        shutil.copyfileobj(file.file, buffer)

    

    video_info = VideoService.get_video_info(str(temp_path))

    

    # Create video record

    video = Video(

        project_id=project_id,

        folder_id=folder_id,

        title=file.filename,

        original_filename=file.filename,

        file_size=file_size,

        duration=video_info.get("duration"),

        fps=video_info.get("fps"),

        resolution=f"{video_info.get('width', 0)}x{video_info.get('height', 0)}",

        status=VideoStatus.UPLOADED.value,

        progress=0,

        created_at=datetime.utcnow(),

        updated_at=datetime.utcnow()

    )

    db.add(video)

    db.flush()

    

    # Clean up any leftover local and storage artifacts from previously deleted/reused video IDs

    try:

        for dir_pattern in [f"hls_{video.id}_*", f"audio_{video.id}", f"transcript_{video.id}", f"tts_{video.id}"]:

            for dir_path in OUTPUT_DIR.glob(dir_pattern):

                try:

                    shutil.rmtree(dir_path, ignore_errors=True)

                    logger.info(f"Cleaned stale dir on new upload: {dir_path}")

                except Exception:

                    pass

        delete_prefix(f"videos/{video.id}/")

        delete_prefix(f"audio/{video.id}/")

        delete_prefix(f"subtitles/{video.id}/")

        delete_prefix(f"dubbing/{video.id}/")

        delete_prefix(f"thumbnails/{video.id}/")

    except Exception as clean_err:

        logger.warning(f"Could not purge stale artifacts on upload for video #{video.id}: {clean_err}")



    # Move file to final location

    safe_filename = f"{video.id}_{file.filename}"

    input_path = UPLOAD_DIR / safe_filename

    shutil.move(str(temp_path), str(input_path))

    video.original_path = str(input_path)



    # Upload original video to Object Storage for multi-container durability

    try:

        content_type = file.content_type or "video/mp4"

        orig_s3_key = f"videos/{video.id}/original{ext}"

        storage_manager.upload_file(str(input_path), orig_s3_key, content_type=content_type)

        logger.info(f"Uploaded original video to Object Storage: {orig_s3_key}")

    except Exception as s3_err:

        logger.warning(f"Could not upload original video to Object Storage: {s3_err}")



    # Auto-extract default thumbnail from uploaded video (at 1.0s or 0.0s)

    try:

        thumb_filename = f"thumb_{video.id}.jpg"

        thumb_local_path = UPLOAD_DIR / thumb_filename

        duration_val = float(video_info.get("duration") or 0)

        ts = 1.0 if duration_val > 1.5 else 0.0

        VideoService.extract_thumbnail(str(input_path), str(thumb_local_path), timestamp=ts)

        thumb_s3_key = f"thumbnails/{video.id}/thumb_default.jpg"

        storage_manager.upload_file(str(thumb_local_path), thumb_s3_key, content_type="image/jpeg")

        video.thumbnail_path = thumb_s3_key

    except Exception as exc:

        logger.warning(f"Could not auto-extract initial thumbnail for video {video.id}: {exc}")

    

    # Create pipeline config with Free defaults (tier-safe)

    config = VideoPipelineConfig(

        video_id=video.id,

        separation_model="htdemucs",

        stt_model="whisper-medium",

        translation_model="nllb_200_1.3b",

        tts_model="edge_tts",

        target_language=target_language,

        created_at=datetime.utcnow(),

        updated_at=datetime.utcnow()

    )

    db.add(config)

    db.commit()

    

    logger.info(f" Video uploaded: {file.filename} (ID: {video.id}, Size: {file_size} bytes, User: {user_id})")

    logger.info(f"   Local path: {input_path}")

    

    return VideoUploadResponse(

        video_id=video.id,

        filename=file.filename,

        status=VideoStatus.UPLOADED.value,

        message="Video uploaded successfully",

        project_id=project_id,

        folder_id=folder_id,

        file_size=file_size

    )





def compute_video_progress_and_step(video: Video, config: Optional[VideoPipelineConfig] = None, db: Optional[Session] = None):

    """

    Computes true physical pipeline progress, current_step, status, has_translation, and translation_path

    based on actual generated assets and artifacts.

    """

    target_lang = (config.target_language if config and getattr(config, "target_language", None) else (video.get("target_language") or "vi")).lower().strip()

    canonical_dir = OUTPUT_DIR / f"transcript_{video.id}"

    translation_file = canonical_dir / f"translation_{target_lang}.json"

    

    # Check if translation file exists or alternate

    has_translation = translation_file.exists()

    translation_path = str(translation_file) if has_translation else None

    

    if not has_translation and video.transcript_path:

        alt_trans = Path(os.path.dirname(video.transcript_path)) / f"translation_{target_lang}.json"

        if alt_trans.exists():

            has_translation = True

            translation_path = str(alt_trans)

            

    # Check any translation_*.json in canonical_dir

    if not has_translation and canonical_dir.exists():

        for f in canonical_dir.glob("translation_*.json"):

            has_translation = True

            translation_path = str(f)

            break



    # If not on disk, check if downstream assets exist (subtitles/dubbing implies translation succeeded)

    if not has_translation:

        if video.subtitle_path or video.dubbed_audio_path or video.output_path:

            has_translation = True

            

    # Do not auto-advance pipeline step/progress if video is freshly uploaded and hasn't started processing

    if video.status == VideoStatus.UPLOADED.value:

        return 0, "upload", VideoStatus.UPLOADED.value, False, None



    # Calculate true progress & milestone step

    if video.output_path or video.status == "completed":

        progress = 100

        current_step = "completed"

        status = "completed"

    elif video.dubbed_audio_path:

        progress = max(int(video.progress or 0), 85)

        current_step = "dubbing"

        status = "processing"

    elif video.subtitle_path:

        progress = max(int(video.progress or 0), 75)

        current_step = "subtitle"

        status = "processing"

    elif has_translation:

        progress = max(int(video.progress or 0), 60)

        current_step = "translation"

        status = "processing"

    elif video.transcript_path:

        progress = max(int(video.progress or 0), 40)

        current_step = "transcript"

        status = "processing"

    elif video.extracted_vocal_path:

        progress = max(int(video.progress or 0), 25)

        current_step = "audio_extract"

        status = "processing"

    else:

        progress = max(int(video.progress or 0), 15)

        current_step = "upload"

        status = video.status or "uploaded"

        

    # Sync back to video entity if out of date

    changed = False

    if video.progress != progress:

        video.progress = progress

        changed = True

    if video.current_step != current_step:

        video.current_step = current_step

        changed = True

    if status == "completed" and video.status != "completed":

        video.status = "completed"

        changed = True

        

    if changed and db:

        try:

            db.commit()

        except Exception:

            pass

            

    return progress, current_step, status, has_translation, translation_path





@router.get("/", response_model=List[VideoListItem])

async def list_videos(

    project_id: Optional[int] = Query(None),

    folder_id: Optional[int] = Query(None),

    root_only: bool = Query(False),

    status: Optional[str] = Query(None),

    limit: int = Query(50, ge=1, le=100),

    offset: int = Query(0, ge=0),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get the authenticated user's uploaded videos."""

    query = db.query(Video).filter(Video.deleted_at.is_(None))

    

    # Filter by user's owned projects

    accessible_pids = [

        r.id for r in db.query(Project.id).filter(Project.owner_id == user_id, Project.deleted_at.is_(None)).all()

    ]



    if not accessible_pids:

        return []



    query = query.filter(Video.project_id.in_(accessible_pids))

    

    if project_id:

        query = query.filter(Video.project_id == project_id)

    if folder_id is not None:

        query = query.filter(Video.folder_id == folder_id)

    elif root_only:

        query = query.filter(Video.folder_id.is_(None))

    if status:

        query = query.filter(Video.status == status)

    

    videos = query.order_by(Video.created_at.desc()).offset(offset).limit(limit).all()

    

    items = []

    for v in videos:

        prog, step, stat, has_trans, _ = compute_video_progress_and_step(v, None, db)

        t_path = getattr(v, "thumbnail_path", None)

        t_url = storage_manager.generate_presigned_url(t_path, expires_in=86400) if t_path else f"/api/videos/{v.id}/thumbnail"

        items.append(

            VideoListItem(

                id=v.id,

                project_id=v.project_id,

                folder_id=v.folder_id,

                title=v.title,

                original_filename=v.original_filename,

                file_size=v.file_size,

                status=stat,

                progress=prog,

                current_step=step,

                target_language=v.get("target_language"),

                duration=v.duration,

                created_at=v.created_at,

                updated_at=v.updated_at,

                has_hls=bool(v.output_path and v.output_path.startswith("videos/")),

                has_translation=has_trans,

                thumbnail_path=t_path,

                thumbnail_url=t_url,

            )

        )

    return items





@router.post("/workspace/chat")

def chat_with_workspace_endpoint(

    payload: VideoChatRequest,

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """

    User Workspace-Level RAG Q&A:

    Answers questions across ALL projects and videos owned by the authenticated user.

    """

    service = VideoUnderstandingService(db=db)

    try:

        return service.chat_with_workspace(

            user_id=user_id,

            message=payload.message,

            model_name=payload.model_name,

            tone=payload.tone,

        )

    except ValueError as e:

        raise HTTPException(400, str(e))

    except Exception as e:

        logger.error(f"Workspace chat failed for user {user_id}: {e}")

        raise HTTPException(500, f"Workspace chat failed: {str(e)}")





@router.get("/workspace/search")

def search_workspace_semantic_endpoint(

    q: str = Query(..., min_length=1, description="Search term or semantic question"),

    limit: int = Query(default=15, ge=1, le=50),

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """

    Multilingual Semantic Search across all videos and projects owned by the user.

    Uses FAISS GPU/CPU vectors to find dialog segments matching concepts or keywords.

    """

    service = VideoUnderstandingService(db=db)

    try:

        results = service.search_workspace_transcripts(

            user_id=user_id,

            query=q,

            limit=limit,

        )

        return {

            "query": q,

            "total_matches": len(results),

            "results": results,

        }

    except Exception as e:

        logger.error(f"Workspace semantic search failed: {e}")

        raise HTTPException(500, f"Semantic search failed: {str(e)}")





@router.get("/{video_id}", response_model=VideoDetailResponse)

async def get_video_details(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get video metadata and processing information."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

    prog, step, stat, has_trans, trans_path = compute_video_progress_and_step(video, config, db)

    

    segments = []

    if video.transcript_path and os.path.exists(video.transcript_path):

        try:

            with open(video.transcript_path, 'r', encoding='utf-8') as f:

                segments = json.load(f).get('segments', [])

        except Exception as e:

            logger.warning(f"Could not load transcript: {e}")



    thumb_path = getattr(video, "thumbnail_path", None)

    thumb_url = storage_manager.generate_presigned_url(thumb_path, expires_in=86400) if thumb_path else f"/api/videos/{video.id}/thumbnail"

    

    return VideoDetailResponse(

        id=video.id,

        project_id=video.project_id,

        folder_id=video.folder_id,

        title=video.title,

        original_filename=video.original_filename,

        file_size=video.file_size,

        original_path=video.original_path,

        extracted_vocal_path=video.extracted_vocal_path,

        background_music_path=video.background_music_path,

        transcript_path=video.transcript_path,

        subtitle_path=video.subtitle_path,

        dubbed_audio_path=video.dubbed_audio_path,

        output_path=video.output_path,

        has_translation=has_trans,

        translation_path=trans_path,

        thumbnail_path=thumb_path,

        thumbnail_url=thumb_url,

        duration=video.duration,

        fps=video.fps,

        resolution=video.resolution,

        status=stat,

        current_step=step,

        progress=prog,

        error_message=video.error_message,

        created_at=video.created_at,

        updated_at=video.updated_at,

        target_language=(config.target_language if config and config.target_language else video.target_language),

        source_language=(config.source_language if config and config.source_language else video.source_language),

        snapshot_data=getattr(video, "snapshot_data", None) or {},

        segments=segments

    )





@router.patch("/{video_id}", response_model=VideoDetailResponse)

async def update_video(

    video_id: int,

    payload: VideoUpdateRequest,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Update video metadata (title rename, move folder, progress snapshot)."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    if payload.title is not None:

        trimmed = payload.title.strip()

        if not trimmed:

            raise HTTPException(400, "Title cannot be empty")

        video.title = trimmed

        

    if payload.folder_id is not None:

        if payload.folder_id == 0:

            # 0 means move to project root

            video.folder_id = None

        else:

            folder = db.query(ProjectFolder).filter(

                ProjectFolder.id == payload.folder_id,

                ProjectFolder.project_id == video.project_id

            ).first()

            if not folder:

                raise HTTPException(404, f"Folder with ID {payload.folder_id} not found in this project")

            video.folder_id = payload.folder_id

            

    if payload.current_step is not None:

        video.current_step = payload.current_step

    if payload.target_language is not None:

        video.target_language = payload.target_language

    if payload.source_language is not None:

        video.source_language = payload.source_language

    if payload.progress is not None:

        video.progress = payload.progress

    if payload.snapshot_data is not None:

        current_snap = getattr(video, "snapshot_data", None) or {}

        if isinstance(current_snap, dict):

            current_snap.update(payload.snapshot_data)

            video.snapshot_data = current_snap

        else:

            video.snapshot_data = payload.snapshot_data

            

    video.updated_at = datetime.utcnow()

    db.commit()

    return await get_video_details(video_id=video_id, db=db, user_id=user_id)





STEP_NAMES = {

    1: "Upload (Bước 1)",

    2: "Transcript (Bước 2)",

    3: "Translation (Bước 3)",

    4: "Subtitle (Bước 4)",

    5: "Dubbing (Bước 5)",

    6: "Review & Export (Bước 6)",

}





@router.post("/{video_id}/snapshot", response_model=VideoDetailResponse)

async def save_video_snapshot(

    video_id: int,

    payload: VideoSnapshotRequest,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Save pipeline progress snapshot to database with persistent timestamp and state."""

    from datetime import timezone, timedelta



    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    current_snap = getattr(video, "snapshot_data", None) or {}

    if not isinstance(current_snap, dict):

        current_snap = {}



    now_utc = datetime.utcnow()

    now_iso = now_utc.isoformat() + "Z"

    now_epoch = int(now_utc.timestamp() * 1000)

    tz_vn = timezone(timedelta(hours=7))

    now_vn_str = datetime.now(tz_vn).strftime("%Y-%m-%d %H:%M:%S (GMT+7)")



    current_snap["saved_at"] = now_iso

    current_snap["saved_at_epoch"] = now_epoch

    current_snap["saved_at_local"] = now_vn_str

    

    if payload.active_step is not None:

        current_snap["active_step"] = payload.active_step

        current_snap["step_name"] = STEP_NAMES.get(payload.active_step, f"Step {payload.active_step}")

    if payload.state_data is not None:

        current_snap.update(payload.state_data)

    

    video.snapshot_data = current_snap

    if payload.current_step is not None:

        video.current_step = payload.current_step

    if payload.target_language is not None:

        video.target_language = payload.target_language

    if payload.progress is not None:

        # Don't regress progress if video already achieved higher execution progress from Celery tasks

        current_prog = video.progress or 0

        if payload.progress >= current_prog or video.status in ["failed", "uploaded"]:

            video.progress = payload.progress

        

    video.updated_at = now_utc

    db.commit()



    step_display = STEP_NAMES.get(payload.active_step, f"Step {payload.active_step}")

    banner = f"""

================================================================================

💾 [SNAPSHOT API CALLED] Pipeline Progress Saved Successfully!

   Video ID       : {video_id} ('{getattr(video, 'title', '')}')

   Active Step    : {payload.active_step} ({step_display})

   Target Language: {video.target_language}

   Progress       : {video.progress}%

   Local Time     : {now_vn_str}

   UTC Timestamp  : {now_iso}

   Epoch (ms)     : {now_epoch}

================================================================================

"""

    print(banner, flush=True)

    logger.warning(f" [SNAPSHOT SAVED] Video {video_id} step={payload.active_step} ({step_display}) progress={video.progress}% at {now_vn_str}")



    return await get_video_details(video_id=video_id, db=db, user_id=user_id)





# ============================================================

# PHASE 5.3: PRO VIDEO EDITING WORKBENCH & UNIFIED 2-WAY SYNC

# ============================================================



@router.get("/{video_id}/pipeline-config", response_model=Dict[str, Any])

async def get_video_pipeline_config(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Retrieve canonical 6-tier pipeline configuration for a video."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

    

    snap = video.snapshot_data or {}

    if isinstance(snap, str):

        try:

            snap = json.loads(snap)

        except Exception:

            snap = {}

    

    cfg_data = snap.get("config_data") or snap.get("preset_config") or {}

    if not isinstance(cfg_data, dict):

        cfg_data = {}

    

    audio_sep = cfg_data.get("audio_separation") or {}

    transcription = cfg_data.get("transcription") or {}

    translation = cfg_data.get("translation") or {}

    tts_dubbing = cfg_data.get("tts_dubbing") or {}

    subtitles = cfg_data.get("subtitles") or {}

    export_muxing = cfg_data.get("export_muxing") or {}



    if config:

        if not audio_sep.get("demucs_model"):

            audio_sep["demucs_model"] = config.separation_model or "htdemucs"

        if not transcription.get("model_size"):

            transcription["model_size"] = config.stt_model or "whisper-medium"

        if "diarization" not in transcription:

            transcription["diarization"] = bool(config.diarization_model)

        if not translation.get("model_name"):

            translation["model_name"] = config.translation_model or "nllb_200_1.3b"

        if not translation.get("target_language"):

            translation["target_language"] = config.target_language or video.target_language or "vi"

        if not tts_dubbing.get("engine"):

            tts_dubbing["engine"] = config.tts_model or "edge_tts"

        if "speed_rate" not in tts_dubbing:

            tts_dubbing["speed_rate"] = config.voice_speed or 1.0



    return {

        "video_id": video_id,

        "preset_id": snap.get("preset_id"),

        "preset_name": snap.get("preset_name"),

        "config_data": {

            "audio_separation": {

                "demucs_model": audio_sep.get("demucs_model") or audio_sep.get("model", "htdemucs"),

                "model": audio_sep.get("model") or audio_sep.get("demucs_model", "htdemucs"),

                "dubbing_mode": audio_sep.get("dubbing_mode", "full_dubbing"),

                "vocal_volume": audio_sep.get("vocal_volume", 0),

                "bgm_volume": audio_sep.get("bgm_volume", 0.7),

                "enable_ducking": audio_sep.get("enable_ducking", True),

                "ducking_level": audio_sep.get("ducking_level", -12),

                "ducking_threshold": audio_sep.get("ducking_threshold", -24),

                "ducking_attack": audio_sep.get("ducking_attack", 100),

                "ducking_release": audio_sep.get("ducking_release", 500),

                "noise_reduction": audio_sep.get("noise_reduction", False),

                "audio_denoise": audio_sep.get("audio_denoise", False),

            },

            "transcription": {

                "model_size": transcription.get("model_size", "whisper_medium"),

                "diarization": transcription.get("diarization", True),

                "min_speakers": transcription.get("min_speakers", 1),

                "max_speakers": transcription.get("max_speakers", 5),

                "filter_fillers": transcription.get("filter_fillers", True),

                "temperature": transcription.get("temperature", 0.0),

            },

            "translation": {

                "model_name": translation.get("model_name") or translation.get("model", "nllb_200_1.3b"),

                "model": translation.get("model") or translation.get("model_name", "nllb_200_1.3b"),

                "source_language": translation.get("source_language", video.source_language or "auto"),

                "target_language": translation.get("target_language", video.target_language or "vi"),

                "tone_style": translation.get("tone_style") or translation.get("tone", "natural"),

                "tone": translation.get("tone") or translation.get("tone_style", "natural"),

                "system_instruction": translation.get("system_instruction") or translation.get("system_prompt", ""),

                "system_prompt": translation.get("system_prompt") or translation.get("system_instruction", ""),

            },

            "tts_dubbing": {

                "engine": tts_dubbing.get("engine", "coqui_xtts_v2"),

                "default_voice_id": tts_dubbing.get("default_voice_id") or tts_dubbing.get("voice_id", "vi_female_loan"),

                "voice_id": tts_dubbing.get("voice_id") or tts_dubbing.get("default_voice_id", "vi_female_loan"),

                "speaker_voice_mapping": tts_dubbing.get("speaker_voice_mapping") or tts_dubbing.get("speaker_mapping", {}),

                "speaker_mapping": tts_dubbing.get("speaker_mapping") or tts_dubbing.get("speaker_voice_mapping", {}),

                "speed_rate": tts_dubbing.get("speed_rate", 1.0),

                "pitch_shift": tts_dubbing.get("pitch_shift", 0),

                "style": tts_dubbing.get("style", "neutral"),

                "track_volumes": tts_dubbing.get("track_volumes", {}),

            },

            "subtitles": {

                "format": subtitles.get("format", "ass"),

                "burn_mode": subtitles.get("burn_mode", "hardsub"),

                "bilingual": subtitles.get("bilingual", False),

                "style_preset": subtitles.get("style_preset", "standard"),

                "effect": subtitles.get("effect", "none"),

                "style": subtitles.get("style") or {

                    "font_name": "Montserrat",

                    "font_size": 22,

                    "primary_color": "#FFFFFF",

                    "outline_color": "#000000",

                    "margin_v": 35,

                },

            },

            "export_muxing": {

                "resolution": export_muxing.get("resolution", "720p"),

                "encoder": export_muxing.get("encoder", "h264_nvenc"),

                "nvenc_preset": export_muxing.get("nvenc_preset", "p4"),

                "bitrate": export_muxing.get("bitrate", "8M"),

                "container": export_muxing.get("container", "mp4"),

                "multi_audio": export_muxing.get("multi_audio", False),

                "multi_audio_tracks": export_muxing.get("multi_audio_tracks", False),

            },

        }

    }





@router.put("/{video_id}/pipeline-config", response_model=Dict[str, Any])

async def update_video_pipeline_config(

    video_id: int,

    payload: Dict[str, Any] = Body(...),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Update 6-tier pipeline configuration for a video and sync to VideoPipelineConfig & snapshot_data."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    cfg_data = payload.get("config_data") if "config_data" in payload else payload

    if not isinstance(cfg_data, dict):

        cfg_data = {}



    audio_sep = cfg_data.get("audio_separation") or {}

    transcription = cfg_data.get("transcription") or {}

    translation = cfg_data.get("translation") or {}

    tts_dubbing = cfg_data.get("tts_dubbing") or {}

    subtitles = cfg_data.get("subtitles") or {}

    export_muxing = cfg_data.get("export_muxing") or {}



    # Enforce model tiering (Pro only models)

    if audio_sep.get("demucs_model"):

        validate_model_access(user_id, audio_sep["demucs_model"])

    if transcription.get("model_size"):

        validate_model_access(user_id, transcription["model_size"])

    if translation.get("model_name"):

        validate_model_access(user_id, translation["model_name"])

    if tts_dubbing.get("engine"):

        validate_model_access(user_id, tts_dubbing["engine"])

    if export_muxing.get("resolution"):

        validate_user_export_resolution(user_id, export_muxing["resolution"])



    target_lang = translation.get("target_language") or video.target_language or "vi"

    source_lang = translation.get("source_language") or video.source_language or "auto"

    video.target_language = target_lang

    video.source_language = source_lang



    snap = video.snapshot_data or {}

    if isinstance(snap, str):

        try:

            snap = json.loads(snap)

        except Exception:

            snap = {}

    snap["config_data"] = cfg_data

    snap["target_language"] = target_lang

    if "preset_id" in payload:

        snap["preset_id"] = payload["preset_id"]

    if "preset_name" in payload:

        snap["preset_name"] = payload["preset_name"]

    video.snapshot_data = snap

    video.updated_at = datetime.utcnow()



    config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

    sep_model = audio_sep.get("demucs_model", "htdemucs")

    stt_model = transcription.get("model_size", "whisper-medium")

    diar = transcription.get("diarization", True)

    diar_model = "pyannote_3.1" if diar else None

    trans_model = translation.get("model_name", "nllb_200_1.3b")

    tts_engine = tts_dubbing.get("engine", "edge_tts")

    speed_rate = float(tts_dubbing.get("speed_rate", 1.0))

    burn_mode = subtitles.get("burn_mode", "hardsub")

    auto_sub = burn_mode != "none"

    auto_dub = tts_engine != "none"



    if not config:

        config = VideoPipelineConfig(

            video_id=video_id,

            target_language=target_lang,

            source_language=source_lang,

            separation_model=sep_model,

            stt_model=stt_model,

            diarization_model=diar_model,

            translation_model=trans_model,

            tts_model=tts_engine,

            voice_speed=speed_rate,

            auto_generate_subtitles=auto_sub,

            auto_generate_dubbing=auto_dub,

            created_at=datetime.utcnow(),

            updated_at=datetime.utcnow(),

        )

        db.add(config)

    else:

        config.target_language = target_lang

        config.source_language = source_lang

        config.separation_model = sep_model

        config.stt_model = stt_model

        config.diarization_model = diar_model

        config.translation_model = trans_model

        config.tts_model = tts_engine

        config.voice_speed = speed_rate

        config.auto_generate_subtitles = auto_sub

        config.auto_generate_dubbing = auto_dub

        config.updated_at = datetime.utcnow()



    db.commit()

    logger.info(f" Video #{video_id} 6-tier pipeline config synchronized successfully.")

    return {"status": "success", "video_id": video_id, "config_data": cfg_data}





@router.post("/{video_id}/save-as-preset", response_model=Dict[str, Any])

async def save_video_config_as_preset(

    video_id: int,

    payload: Dict[str, Any] = Body(...),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Save the video's current customized 6-tier configuration as a new custom PipelinePreset."""

    from app.services.preset_service import PresetService

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    preset_name = payload.get("name")

    if not preset_name or not preset_name.strip():

        raise HTTPException(400, "Preset name is required")

    preset_name = preset_name.strip()

    preset_desc = payload.get("description", f"Tạo từ Video #{video_id}: {video.title or video.original_filename}")



    snap = video.snapshot_data or {}

    if isinstance(snap, str):

        try:

            snap = json.loads(snap)

        except Exception:

            snap = {}

    cfg_data = snap.get("config_data") or {}

    

    config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

    

    audio_sep = cfg_data.get("audio_separation") or {}

    transcription = cfg_data.get("transcription") or {}

    translation = cfg_data.get("translation") or {}

    tts_dubbing = cfg_data.get("tts_dubbing") or {}

    subtitles = cfg_data.get("subtitles") or {}

    export_muxing = cfg_data.get("export_muxing") or {}



    target_lang = translation.get("target_language") or video.target_language or "vi"

    source_lang = translation.get("source_language") or video.source_language or "auto"

    stt_model = transcription.get("model_size") or (config.stt_model if config else "whisper_medium")

    enable_diar = transcription.get("diarization", True)

    if isinstance(enable_diar, dict):

        enable_diar = enable_diar.get("enabled", True)

    trans_model = translation.get("model_name") or (config.translation_model if config else "nllb_200_1.3b")

    tts_engine = tts_dubbing.get("engine") or (config.tts_model if config else "coqui_xtts_v2")

    voice_speed = float(tts_dubbing.get("speed_rate", config.voice_speed if config else 1.0))

    sub_format = subtitles.get("format", "ass")

    burn_sub = subtitles.get("burn_mode") != "none"

    vid_quality = export_muxing.get("resolution", "1080p")

    vid_format = export_muxing.get("container", "mp4")



    preset_data = {

        "name": preset_name,

        "description": preset_desc,

        "target_language": target_lang,

        "source_language": source_lang,

        "stt_model": stt_model,

        "enable_diarization": bool(enable_diar),

        "translation_model": trans_model,

        "tts_model": tts_engine,

        "voice_speed": voice_speed,

        "subtitle_format": sub_format,

        "burn_subtitles": burn_sub,

        "video_quality": vid_quality,

        "video_format": vid_format,

        "config_data": cfg_data,

    }



    created = PresetService.create_preset(user_id=user_id, data=preset_data)

    if not created:

        raise HTTPException(500, "Failed to create preset from video configuration")



    snap["preset_id"] = created["id"]

    snap["preset_name"] = created["name"]

    video.snapshot_data = snap

    db.commit()



    return {"status": "success", "preset": created}





@router.get("/{video_id}/media-info", response_model=Dict[str, Any])

async def get_video_media_info(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Inspect media file technical metadata (FFprobe: resolution, fps, codecs, bitrate, audio channels)."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    file_path = video.original_path

    if not file_path or not os.path.exists(file_path):

        for f in UPLOAD_DIR.glob(f"{video_id}_*"):

            if f.exists():

                file_path = str(f)

                break



    if not file_path or not os.path.exists(file_path):

        return {

            "video_id": video_id,

            "filename": video.original_filename or video.title,

            "file_size": video.file_size or 0,

            "duration": video.duration or 0,

            "resolution": video.resolution or "1920x1080",

            "fps": video.fps or 30.0,

            "video_codec": "h264",

            "audio_codec": "aac",

            "audio_channels": 2,

            "sample_rate": 44100,

            "bitrate": "Unknown"

        }



    info = VideoService.get_video_info(file_path) or {}

    return {

        "video_id": video_id,

        "filename": video.original_filename or video.title,

        "file_size": video.file_size or os.path.getsize(file_path),

        "duration": info.get("duration", video.duration or 0),

        "resolution": info.get("resolution", video.resolution or "1920x1080"),

        "width": info.get("width", 1920),

        "height": info.get("height", 1080),

        "fps": info.get("fps", video.fps or 30.0),

        "video_codec": info.get("video_codec", "h264"),

        "audio_codec": info.get("audio_codec", "aac"),

        "audio_channels": info.get("audio_channels", 2),

        "sample_rate": info.get("sample_rate", 44100),

        "bitrate": info.get("bitrate", "Unknown"),

    }





@router.post("/{video_id}/translation/segments/{segment_id}/rewrite", response_model=Dict[str, Any])

async def rewrite_translation_segment(

    video_id: int,

    segment_id: int,

    payload: Dict[str, Any] = Body(...),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """AI Rewrite a single translated segment: shorter (reduce CPS), casual, formal, or catchy."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    mode = payload.get("mode", "shorter")

    current_text = payload.get("current_text", "").strip()



    if not current_text:

        raise HTTPException(400, "current_text is required for rewriting")



    # High-quality smart Vietnamese concise & tone rewriter

    rewritten = current_text

    if mode == "shorter":

        # Remove common Vietnamese padding words

        padding_words = [

            r"\bthì\b", r"\bmà\b", r"\blà\b", r"\brằng\b", r"\bở đây\b", r"\bthực sự\b",

            r"\bcho chúng ta\b", r"\bnhư bạn biết\b", r"\brất là\b", r"\bđược coi là\b"

        ]

        res = current_text

        for p in padding_words:

            res = re.sub(p, "", res, flags=re.IGNORECASE)

        # Normalize whitespace

        res = re.sub(r"\s+", " ", res).strip()

        rewritten = res if len(res) >= 3 else current_text

    elif mode == "casual":

        rewritten = current_text.replace("chúng tôi", "mình").replace("bạn", "các bạn").replace("rất", "cực kỳ")

    elif mode == "formal":

        rewritten = current_text.replace("mình", "chúng tôi").replace("cực kỳ", "vô cùng").replace("ok", "được chấp thuận")

    elif mode == "catchy":

        rewritten = f"✨ {current_text}!"



    return {

        "status": "success",

        "segment_id": segment_id,

        "mode": mode,

        "original_text": current_text,

        "rewritten_text": rewritten,

    }





@router.post("/{video_id}/tts/segments/{segment_id}", response_model=Dict[str, Any])

@router.post("/{video_id}/tts/segments/{segment_id}/resynthesize", response_model=Dict[str, Any])

async def regenerate_segment_tts(

    video_id: int,

    segment_id: int,

    payload: Dict[str, Any] = Body(...),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Regenerate TTS audio snippet for a single segment (< 1s) with in-place master track re-splicing."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    text = payload.get("text", "").strip()

    if not text:

        raise HTTPException(400, "Text is required")



    voice_id = payload.get("voice_id")

    speed = float(payload.get("speed", 1.0))

    tgt_lang = payload.get("target_language") or video.target_language or "vi"



    # Get vocal path for voice cloning if available

    vocal_path = video.extracted_vocal_path if video.extracted_vocal_path and os.path.exists(video.extracted_vocal_path) else None



    # Load translation segments metadata for segment timing

    translation_file = OUTPUT_DIR / f"transcript_{video_id}" / f"translation_{tgt_lang.lower()}.json"

    segments_meta = []

    if translation_file.exists():

        try:

            with open(translation_file, "r", encoding="utf-8") as tf:

                t_data = json.load(tf)

                segments_meta = t_data.get("segments", [])

        except Exception:

            segments_meta = []



    tts_service = TTSAlignerService()

    result = tts_service.resynthesize_single_segment(

        video_id=video_id,

        segment_id=segment_id,

        new_text=text,

        tgt_lang=tgt_lang,

        vocal_path=vocal_path,

        speed=speed,

        master_output_path=video.dubbed_audio_path,

        segments_meta=segments_meta

    )



    # If translation segments need text update, update translation file too

    if translation_file.exists() and segments_meta:

        updated = False

        for s in segments_meta:

            if s.get("id") == segment_id or segments_meta.index(s) == segment_id:

                s["translated_text"] = text

                updated = True

                break

        if updated:

            try:

                with open(translation_file, "w", encoding="utf-8") as tf:

                    json.dump({"segments": segments_meta}, tf, indent=2, ensure_ascii=False)

            except Exception as e:

                logger.warning(f"Could not update translation json with new segment text: {e}")



    return result





@router.get("/{video_id}/tts/segments/{segment_id}/audio")

async def get_segment_tts_audio(

    video_id: int,

    segment_id: int,

    tgt_lang: Optional[str] = Query(None),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Stream audio snippet for a single segment."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    lang = tgt_lang or video.target_language or "vi"



    candidates = [

        OUTPUT_DIR / f"tts_{video_id}" / lang / "chunks" / f"seg_{segment_id:04d}.wav",

        OUTPUT_DIR / f"tts_{video_id}" / "chunks" / f"seg_{segment_id:04d}.wav",

        OUTPUT_DIR / f"tts_{video_id}" / f"chunks_{lang}" / f"seg_{segment_id:04d}.wav",

        OUTPUT_DIR / f"{video_id}" / "snippets" / f"seg_{segment_id}.wav",

    ]

    for c in candidates:

        if c.exists():

            return FileResponse(str(c), media_type="audio/wav")



    # Try finding in tts directory recursively

    tts_dir = OUTPUT_DIR / f"tts_{video_id}"

    if tts_dir.exists():

        for f in tts_dir.rglob(f"seg_*{segment_id}*.wav"):

            if f.is_file():

                return FileResponse(str(f), media_type="audio/wav")



    # Try downloading from S3

    try:

        from app.services.s3_service import storage_manager

        s3_key = f"dubbing/{video_id}/{lang}/chunks/seg_{segment_id:04d}.wav"

        local_dest = OUTPUT_DIR / f"tts_{video_id}" / lang / "chunks" / f"seg_{segment_id:04d}.wav"

        local_dest.parent.mkdir(parents=True, exist_ok=True)

        if storage_manager.download_file(s3_key, str(local_dest)):

            return FileResponse(str(local_dest), media_type="audio/wav")

    except Exception:

        pass



    raise HTTPException(404, "Snippet audio not found")





def create_range_streaming_response(
    file_path: Path,
    request: Request,
    media_type: str = "video/mp4",
    content_disp: Optional[str] = None
) -> Response:
    file_size = file_path.stat().st_size
    range_header = request.headers.get("range")
    base_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
    }
    if content_disp:
        base_headers["Content-Disposition"] = content_disp

    if not range_header:
        base_headers["Content-Length"] = str(file_size)
        def file_iterator():
            with open(file_path, "rb") as f:
                while chunk := f.read(1024 * 512):
                    yield chunk
        return StreamingResponse(
            file_iterator(),
            status_code=200,
            media_type=media_type,
            headers=base_headers
        )

    match = re.match(r"bytes=(\d+)-(\d*)", range_header.strip())
    if not match:
        return Response(
            status_code=416,
            headers={
                "Content-Range": f"bytes */{file_size}",
                "Accept-Ranges": "bytes",
            }
        )

    start = int(match.group(1))
    end_str = match.group(2)
    end = int(end_str) if end_str else file_size - 1

    if start >= file_size or start > end:
        return Response(
            status_code=416,
            headers={
                "Content-Range": f"bytes */{file_size}",
                "Accept-Ranges": "bytes",
            }
        )

    end = min(end, file_size - 1)
    content_length = (end - start) + 1

    def range_iterator():
        with open(file_path, "rb") as f:
            f.seek(start)
            bytes_left = content_length
            while bytes_left > 0:
                chunk_size = min(1024 * 512, bytes_left)
                data = f.read(chunk_size)
                if not data:
                    break
                bytes_left -= len(data)
                yield data

    response_headers = {
        **base_headers,
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Content-Length": str(content_length),
    }
    return StreamingResponse(
        range_iterator(),
        status_code=206,
        media_type=media_type,
        headers=response_headers
    )


@router.get("/{video_id}/audio/stream")

async def stream_audio_stem(

    video_id: int,

    request: Request,

    kind: str = Query("dubbed", description="'dubbed', 'vocals', 'bgm', or 'original'"),

    token: Optional[str] = Query(None, description="Optional access token for direct media streaming"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Stream audio stem (vocals, bgm, dubbed, or original) directly for Timeline waveform & live mixer."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    file_path = None

    if kind == "dubbed":

        if video.dubbed_audio_path and os.path.exists(video.dubbed_audio_path):

            file_path = video.dubbed_audio_path

        else:

            lang = video.target_language or "vi"

            cand = OUTPUT_DIR / f"tts_{video_id}" / f"tts_{lang}.wav"

            if cand.exists():

                file_path = str(cand)

    elif kind == "vocals":

        if video.extracted_vocal_path and os.path.exists(video.extracted_vocal_path):

            file_path = video.extracted_vocal_path

        else:

            cand = OUTPUT_DIR / f"audio_{video_id}" / "vocals.wav"

            if cand.exists():

                file_path = str(cand)

    elif kind == "bgm":

        if video.background_music_path and os.path.exists(video.background_music_path):

            file_path = video.background_music_path

        else:

            for p in ["no_vocals.wav", "bgm.wav", "accompaniment.wav"]:

                cand = OUTPUT_DIR / f"audio_{video_id}" / p

                if cand.exists():

                    file_path = str(cand)

                    break

    elif kind == "original":

        cand = OUTPUT_DIR / f"audio_{video_id}" / "audio.wav"

        if cand.exists():

            file_path = str(cand)



    if not file_path or not os.path.exists(file_path):

        raise HTTPException(404, f"Audio stem '{kind}' not found for video #{video_id}")

    

    stem_path = Path(file_path)
    safe_ascii = stem_path.name.encode("ascii", "ignore").decode("ascii").strip()
    if not safe_ascii or safe_ascii.startswith("."):
        safe_ascii = f"audio_{video_id}_{kind}.wav"
    encoded_name = urllib.parse.quote(stem_path.name)
    content_disp = f'inline; filename="{safe_ascii}"; filename*=UTF-8\'\'{encoded_name}'

    return create_range_streaming_response(
        file_path=stem_path,
        request=request,
        media_type="audio/wav",
        content_disp=content_disp
    )





@router.post("/{video_id}/overlay/logo")

async def upload_overlay_logo(

    video_id: int,

    file: UploadFile = File(...),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Upload a logo PNG/JPG image to overlay on the video."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    ext = os.path.splitext(file.filename or "logo.png")[1].lower()

    if ext not in [".png", ".jpg", ".jpeg", ".webp", ".svg"]:

        raise HTTPException(400, "Unsupported image format. Please upload PNG, JPG, or WebP.")

        

    logo_dir = OUTPUT_DIR / f"overlays_{video_id}"

    logo_dir.mkdir(parents=True, exist_ok=True)

    for old_file in logo_dir.glob("logo.*"):

        try:

            old_file.unlink()

        except Exception:

            pass

    logo_path = logo_dir / f"logo{ext}"

    

    content = await file.read()

    with open(logo_path, "wb") as f:

        f.write(content)

        

    # Upload to S3

    try:

        from app.services.s3_service import storage_manager

        s3_key = f"overlays/{video_id}/logo{ext}"

        storage_manager.upload_file(str(logo_path), s3_key, content_type=file.content_type or "image/png")

    except Exception as s3_err:

        logger.warning(f"Could not upload logo to S3: {s3_err}")

        

    logo_url = f"/api/videos/{video_id}/overlay/logo?t={int(datetime.utcnow().timestamp())}"

    return {

        "status": "success",

        "video_id": video_id,

        "logo_url": logo_url,

        "logo_path": str(logo_path),

        "file_size": len(content)

    }





@router.get("/{video_id}/overlay/logo")

async def get_overlay_logo(

    video_id: int,

    token: Optional[str] = Query(None, description="Optional access token for direct image loading"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Serve uploaded overlay logo for video."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    logo_dir = OUTPUT_DIR / f"overlays_{video_id}"

    if logo_dir.exists():

        for f in logo_dir.glob("logo.*"):

            if f.is_file():

                ext = f.suffix.lower()

                media = "image/png" if ext == ".png" else "image/jpeg"

                return FileResponse(str(f), media_type=media)

    raise HTTPException(404, "Logo overlay not found")





@router.get("/{video_id}/download")

async def download_video(

    video_id: int,

    kind: str = Query("output", description="'output' or 'original'"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Download translated output video or original uploaded video."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    target_path = None

    target_filename = video.original_filename or f"video_{video_id}.mp4"

    

    if kind == "output":

        if video.output_path and os.path.exists(video.output_path):

            target_path = Path(video.output_path)

            target_filename = f"translated_{video.original_filename or f'{video_id}.mp4'}"

        elif video.dubbed_audio_path and os.path.exists(video.dubbed_audio_path):

            target_path = Path(video.dubbed_audio_path)

            target_filename = f"dubbed_{video_id}.wav"

    

    if not target_path or not target_path.exists():

        # Fallback to original

        if video.original_path and os.path.exists(video.original_path):

            target_path = Path(video.original_path)

        else:

            for file in UPLOAD_DIR.glob(f"{video_id}_*"):

                if file.exists():

                    target_path = file

                    break

    

    if not target_path or not target_path.exists():

        raise HTTPException(404, "Requested video file not found on disk")

        

    safe_ascii = target_filename.encode("ascii", "ignore").decode("ascii").strip()
    if not safe_ascii or safe_ascii.startswith("."):
        safe_ascii = f"artifact_{video_id}"
    encoded_name = urllib.parse.quote(target_filename)
    content_disp = f'attachment; filename="{safe_ascii}"; filename*=UTF-8\'\'{encoded_name}'

    return FileResponse(
        str(target_path),
        media_type="application/octet-stream",
        headers={"Content-Disposition": content_disp}
    )





# ============================================================

# VIDEO THUMBNAIL MANAGEMENT (CRUD & STREAMING)

# ============================================================



@router.get("/{video_id}/thumbnail")

async def get_video_thumbnail(

    video_id: int,

    db: Session = Depends(get_db),

    t: Optional[str] = Query(None, description="Cache buster"),

):

    """

    Get video thumbnail.

    Serves existing thumbnail or auto-extracts from output/original video on-the-fly.

    """

    video = db.query(Video).filter(Video.id == video_id, Video.deleted_at.is_(None)).first()

    if not video:

        raise HTTPException(404, "Video not found")



    thumb_path = getattr(video, "thumbnail_path", None)

    

    # 1. If thumbnail_path is already set, check local or S3

    if thumb_path:

        local_thumb = Path(UPLOAD_DIR) / f"thumb_{video_id}.jpg"

        if local_thumb.exists():

            return FileResponse(

                str(local_thumb),

                media_type="image/jpeg",

                headers={"Cache-Control": "public, max-age=86400"}

            )

        tmp_target = Path(UPLOAD_DIR) / f"tmp_thumb_{video_id}.jpg"

        if storage_manager.download_file(thumb_path, str(tmp_target)):

            return FileResponse(

                str(tmp_target),

                media_type="image/jpeg",

                headers={"Cache-Control": "public, max-age=86400"}

            )

        presigned = storage_manager.generate_presigned_url(thumb_path, expires_in=86400)

        if presigned:

            return RedirectResponse(presigned, status_code=307)



    # 2. Auto-extract from available video file

    source_path = None

    if video.output_path and os.path.exists(video.output_path):

        source_path = str(video.output_path)

    elif video.original_path and os.path.exists(video.original_path):

        source_path = str(video.original_path)

    else:

        for f in UPLOAD_DIR.glob(f"{video_id}_*"):

            if f.exists() and f.suffix.lower() in [".mp4", ".mov", ".avi", ".mkv", ".webm"]:

                source_path = str(f)

                break



    if not source_path and video.original_path and video.original_path.startswith("uploads/"):

        tmp_vid = Path(UPLOAD_DIR) / f"cached_{video_id}.mp4"

        if storage_manager.download_file(video.original_path, str(tmp_vid)):

            source_path = str(tmp_vid)



    if not source_path or not os.path.exists(source_path):

        raise HTTPException(404, "Video media file not available for thumbnail extraction")



    try:

        thumb_filename = f"thumb_{video_id}_{uuid.uuid4().hex[:6]}.jpg"

        local_thumb_path = Path(UPLOAD_DIR) / thumb_filename

        duration_val = float(getattr(video, "duration", 0) or 0)

        ts = 1.0 if duration_val > 1.5 else 0.0

        VideoService.extract_thumbnail(source_path, str(local_thumb_path), timestamp=ts)

        

        s3_key = f"thumbnails/{video_id}/{thumb_filename}"

        storage_manager.upload_file(str(local_thumb_path), s3_key, content_type="image/jpeg")

        

        video.thumbnail_path = s3_key

        video.updated_at = datetime.utcnow()

        db.commit()



        return FileResponse(

            str(local_thumb_path),

            media_type="image/jpeg",

            headers={"Cache-Control": "public, max-age=86400"}

        )

    except Exception as e:

        logger.error(f"Error auto-extracting thumbnail for video {video_id}: {e}")

        raise HTTPException(500, f"Failed to generate thumbnail: {str(e)}")





@router.post("/{video_id}/thumbnail/capture")

async def capture_video_thumbnail(

    video_id: int,

    payload: ThumbnailCaptureRequest,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Capture a frame from original or output video at specified timestamp."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    source_path = None

    if payload.source == "output":

        if video.output_path and os.path.exists(video.output_path):

            source_path = str(video.output_path)

        elif video.output_path and video.output_path.startswith("videos/"):

            tmp_out = Path(UPLOAD_DIR) / f"temp_out_{video_id}.mp4"

            if storage_manager.download_file(video.output_path, str(tmp_out)):

                source_path = str(tmp_out)

    

    if not source_path:

        if video.original_path and os.path.exists(video.original_path):

            source_path = str(video.original_path)

        else:

            for f in UPLOAD_DIR.glob(f"{video_id}_*"):

                if f.exists() and f.suffix.lower() in [".mp4", ".mov", ".avi", ".mkv", ".webm"]:

                    source_path = str(f)

                    break

        if not source_path and video.original_path and video.original_path.startswith("uploads/"):

            tmp_orig = Path(UPLOAD_DIR) / f"temp_orig_{video_id}.mp4"

            if storage_manager.download_file(video.original_path, str(tmp_orig)):

                source_path = str(tmp_orig)



    if not source_path or not os.path.exists(source_path):

        raise HTTPException(404, f"Source video ({payload.source}) not found on disk or storage")



    ts = max(0.0, float(payload.timestamp))

    thumb_filename = f"thumb_{video_id}_{int(ts * 1000)}_{uuid.uuid4().hex[:6]}.jpg"

    local_thumb_path = Path(UPLOAD_DIR) / thumb_filename

    

    try:

        VideoService.extract_thumbnail(source_path, str(local_thumb_path), timestamp=ts)

        s3_key = f"thumbnails/{video_id}/{thumb_filename}"

        storage_manager.upload_file(str(local_thumb_path), s3_key, content_type="image/jpeg")

        

        video.thumbnail_path = s3_key

        video.updated_at = datetime.utcnow()

        db.commit()



        presigned = storage_manager.generate_presigned_url(s3_key, expires_in=86400)

        return {

            "message": "Thumbnail captured successfully",

            "thumbnail_path": s3_key,

            "thumbnail_url": presigned or f"/api/videos/{video_id}/thumbnail?t={int(datetime.utcnow().timestamp())}",

            "timestamp": ts,

            "source": payload.source

        }

    except Exception as e:

        logger.error(f"Failed to capture thumbnail for video {video_id}: {e}")

        raise HTTPException(500, f"Error capturing frame: {str(e)}")





@router.post("/{video_id}/thumbnail/upload")

async def upload_custom_thumbnail(

    video_id: int,

    file: UploadFile = File(...),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Upload a custom image as video thumbnail."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    allowed_types = ["image/jpeg", "image/png", "image/webp", "image/jpg"]

    content_type = file.content_type or "image/jpeg"

    if content_type not in allowed_types:

        raise HTTPException(400, "Only JPEG, PNG, and WebP images are allowed")



    thumb_filename = f"thumb_custom_{video_id}_{uuid.uuid4().hex[:8]}.jpg"

    local_path = Path(UPLOAD_DIR) / thumb_filename

    

    with open(local_path, "wb") as f_out:

        shutil.copyfileobj(file.file, f_out)

        

    s3_key = f"thumbnails/{video_id}/{thumb_filename}"

    storage_manager.upload_file(str(local_path), s3_key, content_type=content_type)

    

    video.thumbnail_path = s3_key

    video.updated_at = datetime.utcnow()

    db.commit()

    

    presigned = storage_manager.generate_presigned_url(s3_key, expires_in=86400)

    return {

        "message": "Custom thumbnail uploaded successfully",

        "thumbnail_path": s3_key,

        "thumbnail_url": presigned or f"/api/videos/{video_id}/thumbnail?t={int(datetime.utcnow().timestamp())}",

    }





@router.post("/{video_id}/thumbnail/auto")

async def auto_extract_thumbnail(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Automatically detect and extract optimal thumbnail from video."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    source = "output" if (video.output_path and os.path.exists(video.output_path)) else "original"

    req = ThumbnailCaptureRequest(timestamp=1.0, source=source)

    return await capture_video_thumbnail(video_id=video_id, payload=req, db=db, user_id=user_id)





@router.delete("/{video_id}/thumbnail")

async def delete_video_thumbnail(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Remove video thumbnail (reverts to default)."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    if getattr(video, "thumbnail_path", None):

        try:

            delete_file(video.thumbnail_path)

        except Exception as e:

            logger.warning(f"Failed to delete thumbnail file from storage: {e}")

        video.thumbnail_path = None

        video.updated_at = datetime.utcnow()

        db.commit()

        

    return {"message": "Thumbnail deleted successfully"}





@router.get("/{video_id}/stream")

async def stream_video_file(

    video_id: int,

    request: Request,

    kind: str = Query("output", description="'output' or 'original'"),

    token: Optional[str] = Query(None, description="Optional access token for direct media streaming"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Stream video file for inline HTML5 video playback in modal."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    target_path = None

    if kind == "output":

        if video.output_path and os.path.exists(video.output_path):

            target_path = Path(video.output_path)

        elif video.output_path and video.output_path.startswith("videos/"):

            presigned = storage_manager.generate_presigned_url(video.output_path, expires_in=3600)

            if presigned:

                return RedirectResponse(presigned, status_code=307)

        else:

            # Check VideoRenderOutput for S3 key or local path

            try:

                from app.models import VideoRenderOutput

                vro = db.query(VideoRenderOutput).filter(

                    VideoRenderOutput.video_id == video.id,

                    VideoRenderOutput.status == "completed",

                ).order_by(desc(VideoRenderOutput.id)).first()

                if vro and vro.output_video_path:

                    if vro.output_video_path.startswith("videos/"):

                        presigned = storage_manager.generate_presigned_url(vro.output_video_path, expires_in=3600)

                        if presigned:

                            return RedirectResponse(presigned, status_code=307)

                    elif os.path.exists(vro.output_video_path):

                        target_path = Path(vro.output_video_path)

            except Exception as e:

                logger.warning(f"Could not check VideoRenderOutput for stream: {e}")

                

    if not target_path or not target_path.exists():

        if video.original_path and os.path.exists(video.original_path):

            target_path = Path(video.original_path)

        else:

            for file in UPLOAD_DIR.glob(f"{video_id}_*"):

                if file.exists() and file.suffix.lower() in [".mp4", ".mov", ".avi", ".mkv", ".webm"]:

                    target_path = file

                    break

        if not target_path and video.original_path and video.original_path.startswith("uploads/"):

            presigned = storage_manager.generate_presigned_url(video.original_path, expires_in=3600)

            if presigned:

                return RedirectResponse(presigned, status_code=307)



    if not target_path or not target_path.exists():
        raise HTTPException(404, "Requested video file not found on disk or storage")
        
    safe_ascii = target_path.name.encode("ascii", "ignore").decode("ascii").strip()
    if not safe_ascii or safe_ascii.startswith("."):
        safe_ascii = f"video_{video_id}.mp4"
    encoded_name = urllib.parse.quote(target_path.name)
    content_disp = f'inline; filename="{safe_ascii}"; filename*=UTF-8\'\'{encoded_name}'

    return create_range_streaming_response(
        file_path=target_path,
        request=request,
        media_type="video/mp4",
        content_disp=content_disp
    )





@router.delete("/{video_id}")

async def delete_video(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Delete a video, soft delete record, and clean up physical and S3/MinIO files."""

    video = db.query(Video).filter(Video.id == video_id, Video.deleted_at.is_(None)).first()

    if not video:

        raise HTTPException(404, "Video not found")

    

    has_access, project = check_user_project_access(video.project_id, user_id, db, required_role="editor")

    if not has_access:

        raise HTTPException(403, "You don't have access to this video")

    

    # 1. Clean up local files

    try:

        for file in UPLOAD_DIR.glob(f"{video_id}_*"):

            try:

                os.remove(file)

                logger.info(f"Deleted local file: {file}")

            except Exception:

                pass

        if video.original_path and os.path.exists(video.original_path):

            try:

                os.remove(video.original_path)

            except Exception:

                pass

        if video.output_path and os.path.exists(video.output_path):

            try:

                os.remove(video.output_path)

            except Exception:

                pass

        for dir_pattern in [f"hls_{video_id}_*", f"audio_{video_id}", f"transcript_{video_id}", f"tts_{video_id}"]:

            for dir_path in OUTPUT_DIR.glob(dir_pattern):

                try:

                    shutil.rmtree(dir_path, ignore_errors=True)

                    logger.info(f"Deleted local dir: {dir_path}")

                except Exception:

                    pass

    except Exception as e:

        logger.warning(f"Could not delete some local files: {e}")



    # 2. Clean up S3 / MinIO storage with Circuit Breaker failover

    try:

        delete_prefix(f"videos/{video_id}/")

        delete_prefix(f"audio/{video_id}/")

        delete_prefix(f"subtitles/{video_id}/")

        delete_prefix(f"dubbing/{video_id}/")

        delete_prefix(f"thumbnails/{video_id}/")

        if video.s3_key:

            delete_file(video.s3_key)

        logger.info(f"[Storage] Successfully cleaned S3/MinIO objects for video {video_id}")

    except Exception as e:

        logger.warning(f"Could not delete S3/MinIO objects for video {video_id}: {e}")

    

    # 3. Soft-delete and release recorded storage quota

    video.deleted_at = datetime.utcnow()

    video.file_size = 0

    db.commit()

    

    return {"status": "deleted", "video_id": video_id, "message": "Video deleted successfully"}





@router.get("/{video_id}/original")

async def get_original_video(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Access/download the original uploaded video."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    if video.original_path and os.path.exists(video.original_path):

        return FileResponse(

            video.original_path,

            media_type="video/mp4",

            filename=video.original_filename

        )

        

    for file in UPLOAD_DIR.glob(f"{video_id}_*"):

        if file.exists():

            return FileResponse(

                file,

                media_type="video/mp4",

                filename=video.original_filename

            )

    

    raise HTTPException(404, "Original video file not found")





# ============================================================

# VIDEO PROCESSING

# ============================================================



@router.post("/{video_id}/process", response_model=StartProcessingResponse)

async def start_processing(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Start the complete AI video-processing workflow with quota and credit enforcement."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    if video.status == VideoStatus.PROCESSING.value:

        raise HTTPException(400, "Video is already processing")

    

    if video.status == VideoStatus.COMPLETED.value:

        raise HTTPException(400, "Video is already completed")

    

    # 1. Enforce concurrent processing limits based on subscription plan

    quota = get_user_effective_quota(user_id=user_id, db=db)

    max_concurrent = quota.get("max_concurrent_jobs", 1)

    active_jobs_count = (

        db.query(PipelineJob)

        .filter(

            PipelineJob.triggered_by == user_id,

            PipelineJob.status.in_([JobStatus.QUEUED.value, JobStatus.PROCESSING.value])

        )

        .count()

    )

    if active_jobs_count >= max_concurrent:

        raise HTTPException(

            status.HTTP_429_TOO_MANY_REQUESTS,

            f"Concurrent processing limit reached ({active_jobs_count}/{max_concurrent} active jobs). Please wait for active jobs to complete."

        )

    

    config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

    if not config:

        raise HTTPException(404, "Pipeline config not found")



    # Enforce model tier access on pipeline execution

    if config.separation_model:

        validate_model_access(user_id, config.separation_model)

    if config.stt_model:

        validate_model_access(user_id, config.stt_model)

    if config.translation_model:

        validate_model_access(user_id, config.translation_model)

    if config.tts_model:

        validate_model_access(user_id, config.tts_model)



    # 2. Enforce Word Quota deduction (Tokenize / Word-based subscription with Model Multipliers)

    stt_multiplier = get_model_word_multiplier(config.stt_model or "whisper-medium", default_multiplier=1)

    trans_multiplier = get_model_word_multiplier(config.translation_model or "nllb_200_1.3b", default_multiplier=1)

    tts_multiplier = get_model_word_multiplier(config.tts_model or "edge_tts", default_multiplier=1)

    pipeline_word_multiplier = max(1, stt_multiplier + trans_multiplier + tts_multiplier)



    raw_words = TokenizerService.estimate_video_words(video.duration or 60.0)

    words_needed = raw_words * pipeline_word_multiplier



    quota = get_user_effective_quota(user_id)

    rem_words = quota.get("words", {}).get("remaining_words", 0)

    if rem_words < words_needed:

        raise HTTPException(

            status.HTTP_402_PAYMENT_REQUIRED,

            f"Không đủ hạn mức từ (word quota) để xử lý video (~{words_needed} từ cần thiết, còn lại: {rem_words} từ). Vui lòng nâng cấp gói."

        )



    deduct_user_words(

        user_id=user_id,

        words_amount=words_needed,

        service_type="COMPLETE_PIPELINE",

        description=f"Full pipeline #{video_id} ({raw_words} từ x {pipeline_word_multiplier}x = {words_needed} từ)",

        video_id=video_id,

    )

    

    existing_job = (db.query(PipelineJob)

                   .filter(PipelineJob.video_id == video_id)

                   .filter(PipelineJob.status.in_([JobStatus.QUEUED.value, JobStatus.PROCESSING.value]))

                   .first())

    

    if existing_job:

        raise HTTPException(400, f"A job is already running (status: {existing_job.status})")

    

    job_service = JobService(db)

    job = job_service.create_job(

        video_id=video_id,

        triggered_by=user_id,

        config={

            "target_language": config.target_language,

            "source_language": config.source_language,

            "project_id": video.project_id

        }

    )

    

    task = process_video_pipeline.delay(video_id, user_id, str(job.id))

    

    job.config_json = {

        **(job.config_json or {}),

        "celery_task_id": task.id

    }

    db.commit()

    

    logger.info(f" Processing started for video {video_id} (Celery Task: {task.id}, Words: {words_needed})")

    

    return StartProcessingResponse(

        job_id=str(job.id),

        video_id=video_id,

        status="processing_started",

        message=f"Processing started. Task ID: {task.id}. Poll /jobs/{job.id}/status for progress."

    )





@router.post("/{video_id}/process/cancel", response_model=JobCancelResponse)

async def cancel_processing(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Cancel an active processing job and refund credits."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    job = db.query(PipelineJob).filter(

        PipelineJob.video_id == video_id,

        PipelineJob.status.in_([JobStatus.QUEUED.value, JobStatus.PROCESSING.value])

    ).first()

    

    if not job:

        raise HTTPException(404, "No active processing job found")

    

    job_service = JobService(db)

    

    if job.config_json and job.config_json.get("celery_task_id"):

        try:

            from celery.result import AsyncResult

            from app.tasks.celery_app import celery_app

            task = AsyncResult(job.config_json["celery_task_id"], app=celery_app)

            task.revoke(terminate=True)

            logger.info(f"Revoked Celery task: {job.config_json['celery_task_id']}")

        except Exception as e:

            logger.warning(f"Could not revoke Celery task: {e}")

    

    job_service.update_job_status(job.id, JobStatus.CANCELLED, error_message="Cancelled by user")

    

    # Refund word quota

    config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

    m_mult = 1

    if config:

        stt_m = get_model_word_multiplier(config.stt_model or "whisperx_large_v3", default_multiplier=1)

        trans_m = get_model_word_multiplier(config.translation_model or "nllb_200_1.3b", default_multiplier=1)

        tts_m = get_model_word_multiplier(config.tts_model or "xtts_v2", default_multiplier=1)

        m_mult = max(1, stt_m + trans_m + tts_m)

    refund_words = TokenizerService.estimate_video_words(video.duration or 60.0) * m_mult

    refund_user_words(user_id=user_id, words_amount=refund_words, description=f"Refund for cancelled video #{video_id}", video_id=video_id)

    

    return JobCancelResponse(status="cancelled", job_id=str(job.id), message="Processing cancelled")





@router.get("/{video_id}/status", response_model=JobStatusResponse)

async def get_video_status(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Return current processing status and progress."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    job = db.query(PipelineJob).filter(

        PipelineJob.video_id == video_id

    ).order_by(PipelineJob.created_at.desc()).first()

    

    if not job:

        return JobStatusResponse(

            job_id="",

            video_id=video_id,

            status="idle",

            progress=0,

            current_step=None,

            error_message=None,

            started_at=None,

            finished_at=None,

            created_at=datetime.utcnow().isoformat(),

            tasks=[]

        )

    

    job_service = JobService(db)

    return job_service.get_job_status(job.id)





@router.get("/{video_id}/logs")

async def get_video_logs(

    video_id: int,

    limit: int = Query(100, ge=1, le=1000),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Return processing logs/errors for debugging."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    job = db.query(PipelineJob).filter(

        PipelineJob.video_id == video_id

    ).order_by(PipelineJob.created_at.desc()).first()

    

    if not job:

        raise HTTPException(404, "No processing job found")

    

    logs = db.query(PipelineTaskLog).filter(

        PipelineTaskLog.job_id == job.id

    ).order_by(PipelineTaskLog.created_at.desc()).limit(limit).all()

    

    return [

        {

            "step": log.step_name,

            "status": log.status,

            "log_output": log.log_output,

            "error_trace": log.error_trace,

            "duration_ms": log.duration_ms,

            "created_at": log.created_at.isoformat()

        }

        for log in logs

    ]





# ============================================================

# AUDIO PROCESSING

# ============================================================



@router.post("/{video_id}/audio/extract")

async def extract_audio(

    video_id: int,

    response: Response,

    sync: bool = Query(False, description="Run synchronously instead of dispatching to Celery worker"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Extract audio from the uploaded video (supports HTTP 202 Async & Sync)."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    video_path = None

    if video.original_path and os.path.exists(video.original_path):

        video_path = video.original_path

    else:

        for file in sorted(UPLOAD_DIR.glob(f"{video_id}_*"), key=lambda f: f.stat().st_size, reverse=True):

            if file.suffix.lower() in [".mp4", ".mov", ".avi", ".mkv", ".webm"] and file.stat().st_size > 1024:

                video_path = str(file)

                break

    

    if not video_path:

        raise HTTPException(404, "Video file not found")



    if not sync:

        from app.services.job_service import JobService

        from app.tasks.video_tasks import task_extract_audio_step

        from app.core.config import REDIS_URL

        import redis



        job_service = JobService(db)

        job = job_service.create_job(

            video_id=video_id,

            triggered_by=user_id,

            config={

                "mode": "single_step",

                "step": "audio_extract"

            },

            step="audio_extract"

        )



        task = task_extract_audio_step.delay(video_id, user_id, str(job.id))

        job_cfg = job.config_json or {}

        if isinstance(job_cfg, str):

            try:

                job_cfg = json.loads(job_cfg)

            except Exception:

                job_cfg = {}

        job_cfg["celery_task_id"] = task.id

        job.config_json = job_cfg

        db.commit()



        response.status_code = status.HTTP_202_ACCEPTED

        return {

            "video_id": video_id,

            "job_id": str(job.id),

            "celery_task_id": task.id,

            "step": "audio_extract",

            "status": "processing",

            "message": "Audio extraction task dispatched to background worker"

        }



    audio_service = AudioService()

    output_dir = OUTPUT_DIR / f"audio_{video_id}"

    output_dir.mkdir(parents=True, exist_ok=True)

    output_path = output_dir / "audio.wav"

    

    try:

        await run_in_threadpool(audio_service.extract_audio, video_path, str(output_path))

        video.extracted_vocal_path = str(output_path)

        video.current_step = "audio_extract"

        video.progress = max(int(video.progress or 0), 25)

        db.commit()

        

        return {

            "video_id": video_id,

            "status": "completed",

            "audio_path": str(output_path),

            "message": "Audio extracted successfully"

        }

    except Exception as e:

        raise HTTPException(500, f"Audio extraction failed: {str(e)}")





@router.get("/{video_id}/audio")

async def get_audio(

    video_id: int,

    download: bool = Query(False),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get information about the extracted audio or download it."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    audio_files = []

    audio_dir = OUTPUT_DIR / f"audio_{video_id}"

    if audio_dir.exists():

        for f in audio_dir.glob("*.wav"):

            audio_files.append({

                "name": f.name,

                "path": str(f),

                "size": os.path.getsize(f)

            })

    

    if download and audio_files:

        return FileResponse(

            audio_files[0]["path"],

            media_type="audio/wav",

            filename=f"audio_{video_id}.wav"

        )

    

    return {

        "video_id": video_id,

        "audio_files": audio_files,

        "extracted_vocal_path": video.extracted_vocal_path,

        "background_music_path": video.background_music_path,

        "count": len(audio_files),

        "status": "available" if audio_files else "not_extracted"

    }





@router.get("/{video_id}/audio/vocals")

async def get_audio_vocals(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Download or stream isolated vocal stem for a video."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    vocal_path = None

    if video.extracted_vocal_path and os.path.exists(video.extracted_vocal_path):

        vocal_path = video.extracted_vocal_path

    else:

        candidate = OUTPUT_DIR / f"audio_{video_id}" / "vocals.wav"

        if candidate.exists():

            vocal_path = str(candidate)



    if not vocal_path or not os.path.exists(vocal_path):

        raise HTTPException(404, f"Vocal stem not found for video #{video_id}")



    safe_title = (video.title or f"video_{video_id}").replace('"', "").strip()

    return FileResponse(

        vocal_path,

        media_type="audio/wav",

        filename=f"Vocal_Stem_{safe_title}.wav",

        headers={"Content-Disposition": f'attachment; filename="Vocal_Stem_{video_id}.wav"'}

    )





@router.get("/{video_id}/audio/background")

async def get_audio_background(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Download or stream isolated background music stem for a video."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    bgm_path = None

    if video.background_music_path and os.path.exists(video.background_music_path):

        bgm_path = video.background_music_path

    else:

        for p in ["no_vocals.wav", "bgm.wav", "accompaniment.wav"]:

            candidate = OUTPUT_DIR / f"audio_{video_id}" / p

            if candidate.exists():

                bgm_path = str(candidate)

                break



    if not bgm_path or not os.path.exists(bgm_path):

        raise HTTPException(404, f"Background music stem not found for video #{video_id}")



    safe_title = (video.title or f"video_{video_id}").replace('"', "").strip()

    return FileResponse(

        bgm_path,

        media_type="audio/wav",

        filename=f"Background_Music_{safe_title}.wav",

        headers={"Content-Disposition": f'attachment; filename="Background_Music_{video_id}.wav"'}

    )





@router.get("/{video_id}/audio/dubbed")

async def get_audio_dubbed(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Download or stream generated dubbed voice track for a video."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    dub_path = None

    if video.dubbed_audio_path and os.path.exists(video.dubbed_audio_path):

        dub_path = video.dubbed_audio_path

    else:

        candidate = OUTPUT_DIR / f"tts_{video_id}" / "dubbed_audio.wav"

        if candidate.exists():

            dub_path = str(candidate)

        else:

            lang = video.target_language or "vi"

            cand_lang = OUTPUT_DIR / f"tts_{video_id}" / f"tts_{lang}.wav"

            if cand_lang.exists():

                dub_path = str(cand_lang)



    if not dub_path or not os.path.exists(dub_path):

        raise HTTPException(404, f"Dubbed audio not found for video #{video_id}")



    safe_title = (video.title or f"video_{video_id}").replace('"', "").strip()

    return FileResponse(

        dub_path,

        media_type="audio/wav",

        filename=f"Dubbed_Audio_{safe_title}.wav",

        headers={"Content-Disposition": f'attachment; filename="Dubbed_Audio_{video_id}.wav"'}

    )





@router.get("/{video_id}/transcript/download")

async def download_transcript_file(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Download full raw transcript JSON file for a video."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    trans_path = None

    if video.transcript_path and os.path.exists(video.transcript_path):

        trans_path = video.transcript_path

    else:

        alt_path1 = OUTPUT_DIR / f"transcript_{video_id}" / "transcript.json"

        alt_path2 = OUTPUT_DIR / f"video_{video_id}" / "transcript.json"

        if alt_path1.exists():

            trans_path = str(alt_path1)

        elif alt_path2.exists():

            trans_path = str(alt_path2)



    if not trans_path or not os.path.exists(trans_path):

        raise HTTPException(404, f"Transcript file not found for video #{video_id}")



    safe_title = (video.title or f"video_{video_id}").replace('"', "").strip()

    return FileResponse(

        trans_path,

        media_type="application/json",

        filename=f"Transcript_{safe_title}.json",

        headers={"Content-Disposition": f'attachment; filename="Transcript_{video_id}.json"'}

    )





# ============================================================

# TRANSCRIPTION / WHISPER

# ============================================================



@router.post("/{video_id}/transcription")

async def start_transcription(

    video_id: int,

    response: Response,

    enable_diarization: bool = Query(True, description="Enable Pyannote speaker diarization"),

    sync: bool = Query(False, description="Run synchronously instead of dispatching to Celery worker"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Start Whisper/WhisperX transcription with speaker detection (supports 202 Async & Sync)."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    # ✅ Check if vocal track exists (separated audio or raw extracted audio)

    vocal_path = video.extracted_vocal_path

    if not vocal_path or not os.path.exists(vocal_path):

        # Auto-fallback: check if canonical raw audio exists

        canonical_audio = OUTPUT_DIR / f"audio_{video_id}" / "audio.wav"

        if canonical_audio.exists():

            vocal_path = str(canonical_audio)

            video.extracted_vocal_path = vocal_path

            db.commit()

        else:

            # Auto extract audio synchronously on demand so user doesn't hit 400

            video_path = video.original_path

            if not video_path or not os.path.exists(video_path):

                for f in UPLOAD_DIR.glob(f"{video_id}_*"):

                    if f.exists() and f.suffix.lower() in [".mp4", ".mov", ".avi", ".mkv", ".webm"]:

                        video_path = str(f)

                        break

            if video_path and os.path.exists(video_path):

                from app.services import AudioService

                audio_svc = AudioService()

                out_dir = OUTPUT_DIR / f"audio_{video_id}"

                out_dir.mkdir(parents=True, exist_ok=True)

                raw_out = out_dir / "audio.wav"

                logger.info(f" Auto-extracting audio for video #{video_id} before transcription...")

                audio_svc.extract_audio(video_path, str(raw_out))

                if raw_out.exists():

                    vocal_path = str(raw_out)

                    video.extracted_vocal_path = vocal_path

                    video.current_step = "audio_extract"

                    db.commit()

            

            if not vocal_path or not os.path.exists(vocal_path):

                raise HTTPException(400, "Audio not ready. Vui lòng kiểm tra lại file video hoặc thực hiện trích xuất âm thanh.")

    

    # ✅ If the vocal path ends with "audio.wav", it's raw audio - suggest separation

    if vocal_path.endswith("audio.wav"):

        logger.warning(f"Raw audio used for transcription, not separated vocals")

    

    # Enforce AI credit deduction for STT from ai_models table

    config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

    stt_model = config.stt_model if config and config.stt_model else "whisperx_large_v3"

    validate_model_access(user_id, stt_model)

    stt_multiplier = get_model_word_multiplier(stt_model, default_multiplier=1)

    raw_words = TokenizerService.estimate_video_words(video.duration or 60.0)

    words_needed = raw_words * stt_multiplier



    quota = get_user_effective_quota(user_id)

    rem_words = quota.get("words", {}).get("remaining_words", 0)

    if rem_words < words_needed:

        raise HTTPException(

            status.HTTP_402_PAYMENT_REQUIRED,

            f"Không đủ hạn mức từ (word quota) cho nhận dạng STT (~{words_needed} từ cần thiết, còn lại: {rem_words} từ). Vui lòng nâng cấp gói."

        )



    deduct_user_words(

        user_id=user_id,

        words_amount=words_needed,

        service_type="WHISPER_STT",

        description=f"STT ({stt_model}, {stt_multiplier}x) for video #{video_id} ({words_needed} words)",

        video_id=video_id,

    )

    

    # ============================================================

    # ASYNCHRONOUS CELERY DISPATCH (Default Mode: HTTP 202 Accepted)

    # ============================================================

    if not sync:

        from app.services.job_service import JobService

        from app.tasks.video_tasks import task_transcribe_step

        from app.core.config import REDIS_URL

        import redis



        # Concurrency Lock via Redis

        lock_key = f"lock:video:{video_id}:step:transcript"

        r = None

        try:

            r = redis.Redis.from_url(REDIS_URL)

            acquired = r.set(lock_key, "active", nx=True, ex=1800)

            if not acquired:

                refund_user_words(

                    user_id=user_id,

                    words_amount=words_needed,

                    reason=f"Duplicate transcription request for video #{video_id}",

                    video_id=video_id,

                )

                raise HTTPException(

                    status.HTTP_409_CONFLICT,

                    "Transcription task is already in progress for this video."

                )

        except HTTPException:

            raise

        except Exception as re_err:

            logger.warning(f"Could not check Redis lock: {re_err}")



        try:

            job_service = JobService(db)

            job = job_service.create_job(

                video_id=video_id,

                triggered_by=user_id,

                config={

                    "stt_model": stt_model,

                    "words_needed": words_needed,

                    "enable_diarization": enable_diarization,

                    "mode": "single_step",

                    "step": "transcript"

                },

                step="transcript"

            )



            task = task_transcribe_step.delay(video_id, user_id, enable_diarization, str(job.id), stt_model)

            job_cfg = job.config_json or {}

            if isinstance(job_cfg, str):

                try:

                    job_cfg = json.loads(job_cfg)

                except Exception:

                    job_cfg = {}

            job_cfg["celery_task_id"] = task.id

            job.config_json = job_cfg

            db.commit()



            response.status_code = status.HTTP_202_ACCEPTED

            return {

                "video_id": video_id,

                "job_id": str(job.id),

                "celery_task_id": task.id,

                "step": "transcript",

                "status": "processing",

                "message": "Transcription task dispatched to background worker"

            }

        except Exception as te:

            logger.error(f"Failed to dispatch Celery task for video {video_id}: {te}")

            if r:

                try:

                    r.delete(lock_key)

                except Exception:

                    pass

            refund_user_words(

                user_id=user_id,

                words_amount=words_needed,

                reason=f"Failed to dispatch transcription task for video #{video_id}",

                video_id=video_id,

            )

            raise HTTPException(500, f"Failed to dispatch transcription worker: {str(te)}")



    # ============================================================

    # SYNCHRONOUS FALLBACK EXECUTION (When sync=True)

    # ============================================================

    stt_service = STTService(model_size=stt_model)

    

    try:

        # ============================================================

        # MILESTONE 1: Whisper STT (Immediate Persistence)

        # ============================================================

        logger.info(f" Starting Whisper STT for video #{video_id} on {vocal_path}...")

        segments, detected_lang = await run_in_threadpool(stt_service.transcribe_audio, vocal_path)

        

        # Ensure default speaker label on all segments

        for seg in segments:

            if not seg.get("speaker"):

                seg["speaker"] = "SPEAKER_01"



        transcript_dir = OUTPUT_DIR / f"transcript_{video_id}"

        transcript_dir.mkdir(parents=True, exist_ok=True)

        transcript_path = transcript_dir / "transcript.json"



        with open(transcript_path, 'w', encoding='utf-8') as f:

            json.dump({

                "language": detected_lang,

                "segments": segments

            }, f, indent=2)



        # Enforce word quota deduction for tokenize-based subscription

        raw_words = TokenizerService.count_segments_words(segments)

        if raw_words <= 0:

            raw_words = TokenizerService.estimate_video_words(video.duration or 60.0)

        multiplier = get_model_word_multiplier(stt_model, default_multiplier=1)

        transcribed_words = raw_words * multiplier

        deduct_user_words(

            user_id=user_id,

            words_amount=transcribed_words,

            service_type="WHISPER_STT",

            description=f"Whisper STT ({stt_model}, {multiplier}x) for video #{video_id} ({transcribed_words} words)",

            video_id=video_id,

        )



        # Commit Milestone 1 immediately: DB records with default SPEAKER_01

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

        logger.info(f" STT Milestone 1 committed to DB: video #{video_id}, {len(segments)} segments, {transcribed_words} words")



        # ============================================================

        # MILESTONE 2: Diarization Enrichment (Soft Timeout & Fallback)

        # ============================================================

        diarization_message = "Transcription completed"

        if enable_diarization:

            from app.services.diarization_service import DiarizationService

            diar_service = DiarizationService()

            if diar_service.is_available():

                diar_timeout = int(os.getenv("DIARIZATION_TIMEOUT", "150"))

                try:

                    logger.info(f" Running Pyannote diarization on {vocal_path} (soft timeout: {diar_timeout}s)...")

                    import asyncio

                    diar_segments = await asyncio.wait_for(

                        run_in_threadpool(diar_service.diarize, vocal_path),

                        timeout=diar_timeout

                    )

                    segments = diar_service.assign_speakers_to_transcript(

                        str(transcript_path), diar_segments, output_path=str(transcript_path)

                    )

                    

                    unique_speakers = sorted(list(set(seg.get("speaker") or "SPEAKER_01" for seg in segments)))

                    if not unique_speakers:

                        unique_speakers = ["SPEAKER_01"]



                    # Only update DB if multiple speakers were found

                    if len(unique_speakers) > 1 or unique_speakers != ["SPEAKER_01"]:

                        logger.info(f" Updating speaker profiles for {unique_speakers} on video #{video_id}")

                        db.query(TranscriptSegment).filter(TranscriptSegment.video_id == video_id).delete()

                        db.query(SpeakerProfile).filter(SpeakerProfile.video_id == video_id).delete()

                        db.flush()



                        speaker_id_map = {}

                        for speaker_label in unique_speakers:

                            speaker = SpeakerProfile(

                                video_id=video_id,

                                speaker_label=speaker_label,

                                language=detected_lang,

                                created_at=datetime.utcnow(),

                                updated_at=datetime.utcnow()

                            )

                            db.add(speaker)

                            db.flush()

                            speaker_id_map[speaker_label] = speaker.id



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

                        diarization_message = f"Transcription completed ({len(unique_speakers)} speakers detected)"



                        # Extract voice samples non-critically

                        for speaker_label, spk_id in speaker_id_map.items():

                            try:

                                spk_seg = next((s for s in segments if s.get("speaker") == speaker_label and (float(s.get("end", 0)) - float(s.get("start", 0))) >= 1.0), None)

                                start_sec = float(spk_seg.get("start", 0.0)) if spk_seg else 0.0

                                dur_sec = min(float(spk_seg.get("end", start_sec + 8.0)) - start_sec, 8.0) if spk_seg else 8.0

                                if dur_sec < 3.0:

                                    dur_sec = 8.0



                                sample_dir = OUTPUT_DIR / f"audio_{video_id}"

                                sample_dir.mkdir(parents=True, exist_ok=True)

                                sample_file = sample_dir / f"speaker_{spk_id}_sample.wav"

                                

                                import subprocess

                                cmd = [

                                    "ffmpeg", "-y",

                                    "-ss", str(start_sec),

                                    "-t", str(dur_sec),

                                    "-i", vocal_path,

                                    "-vn", "-ac", "1", "-ar", "24000",

                                    "-c:a", "pcm_s16le",

                                    str(sample_file)

                                ]

                                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

                                if sample_file.exists():

                                    spk_record = db.query(SpeakerProfile).filter(SpeakerProfile.id == spk_id).first()

                                    if spk_record:

                                        spk_record.voice_sample_path = str(sample_file)

                                        db.commit()

                            except Exception as se:

                                logger.warning(f"Could not pre-extract voice sample for speaker {spk_id}: {se}")

                    else:

                        diarization_message = "Transcription completed (single speaker detected)"

                except asyncio.TimeoutError:

                    logger.warning(f" Pyannote diarization timed out after {diar_timeout}s for video #{video_id}. Retaining single-speaker fallback.")

                    diarization_message = "Transcription completed (single-speaker fallback due to CPU timeout)"

                except Exception as de:

                    logger.warning(f" Pyannote diarization error for video #{video_id}: {de}. Retaining single-speaker fallback.")

                    diarization_message = f"Transcription completed (single-speaker fallback: {de})"

            else:

                logger.info("Diarization model unavailable or HF_TOKEN not set, defaulting to SPEAKER_01")

                diarization_message = "Transcription completed (single-speaker mode)"

        else:

            logger.info(f"Diarization skipped as per enable_diarization=False for video #{video_id}")

            diarization_message = "Transcription completed (diarization disabled)"

        

        return {

            "video_id": video_id,

            "status": "completed",

            "language": detected_lang,

            "segments": segments,

            "total_segments": len(segments),

            "message": diarization_message

        }

    except Exception as e:

        logger.exception(f"Transcription failed for video #{video_id}: {e}")

        try:

            refund_user_words(

                user_id=user_id,

                words_amount=words_needed,

                reason=f"Failed transcription for video #{video_id}",

                video_id=video_id,

            )

        except Exception as ref_err:

            logger.error(f"Failed to refund words for user {user_id}: {ref_err}")

@router.get("/{video_id}/steps-summary")

async def get_video_steps_summary(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """

    Get comprehensive real-time status, active Celery tasks, and artifacts of all 6 pipeline steps.

    Provides data for step gating, F5 resilience, and active task progress.

    """

    from app.models import TranscriptSegment, TranslationSegment

    from app.services.job_service import JobService

    from app.models.enums import JobStatus

    

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    job_service = JobService(db)

    latest_job = job_service.get_job_by_video(video_id)

    

    # Check active Celery task from latest job

    active_task = None

    if latest_job and latest_job.status in (JobStatus.PROCESSING.value, JobStatus.QUEUED.value):

        cfg = latest_job.config_json or {}

        if isinstance(cfg, str):

            try:

                cfg = json.loads(cfg)

            except Exception:

                cfg = {}

        celery_task_id = cfg.get("celery_task_id")

        task_progress = latest_job.progress or 0

        task_message = None

        task_step = latest_job.current_step



        is_task_dead = False

        if celery_task_id:

            try:

                from celery.result import AsyncResult

                from app.tasks.celery_app import celery_app

                async_res = AsyncResult(celery_task_id, app=celery_app)

                if async_res.state in ("FAILURE", "REVOKED"):

                    is_task_dead = True

                    latest_job.status = JobStatus.FAILED.value

                    latest_job.error_message = str(async_res.result or "Celery task failed or was revoked")

                    db.commit()

                elif async_res.state == "SUCCESS":

                    is_task_dead = True

                    latest_job.status = JobStatus.COMPLETED.value

                    latest_job.progress = 100

                    db.commit()

                elif async_res.state == "PROCESSING" and isinstance(async_res.info, dict):

                    meta = async_res.info

                    if "progress" in meta and isinstance(meta["progress"], (int, float)):

                        task_progress = max(task_progress, int(meta["progress"]))

                    if "message" in meta:

                        task_message = meta["message"]

                    if "step" in meta:

                        task_step = meta["step"]

            except Exception:

                pass



        if not is_task_dead:

            active_task = {

                "job_id": str(latest_job.id),

                "celery_task_id": celery_task_id,

                "status": latest_job.status,

                "current_step": task_step,

                "progress": task_progress,

                "message": task_message,

                "error_message": latest_job.error_message

            }

    

    # Check artifacts on disk and DB (only if video has moved past uploaded state or has DB segments)

    is_fresh_upload = (video.status == VideoStatus.UPLOADED.value)



    transcript_count = db.query(TranscriptSegment).filter(TranscriptSegment.video_id == video_id).count()

    has_transcript = transcript_count > 0 or (not is_fresh_upload and bool(video.transcript_path and os.path.exists(video.transcript_path)))



    has_vocal = not is_fresh_upload and bool(video.extracted_vocal_path and os.path.exists(video.extracted_vocal_path))

    has_bgm = not is_fresh_upload and bool(video.background_music_path and os.path.exists(video.background_music_path))

    

    translation_count = 0

    try:

        cur = db.conn.cursor()

        cur.execute(

            "SELECT COUNT(*) FROM translation_segments ts JOIN transcript_segments tr ON ts.transcript_segment_id = tr.id WHERE tr.video_id = %s",

            (video_id,)

        )

        row = cur.fetchone()

        translation_count = row[0] if row else 0

    except Exception:

        translation_count = 0



    has_trans_file = False

    if not is_fresh_upload:

        trans_dir = OUTPUT_DIR / f"transcript_{video_id}"

        if trans_dir.exists():

            try:

                has_trans_file = any(f.name.startswith("translation_") and f.name.endswith(".json") for f in trans_dir.iterdir())

            except Exception:

                has_trans_file = False



    has_translation = translation_count > 0 or has_trans_file or (not is_fresh_upload and bool(getattr(video, "has_translation", False)))

    

    # Strict Sequential Prerequisite Chain (Prevents skipping or premature completion when reusing videos/stale fields)

    has_subtitle = has_translation and not is_fresh_upload and bool(video.subtitle_path and os.path.exists(video.subtitle_path))

    has_dubbing = has_subtitle and not is_fresh_upload and bool(video.dubbed_audio_path and os.path.exists(video.dubbed_audio_path))

    has_export = has_dubbing and not is_fresh_upload and bool(video.output_path and os.path.exists(video.output_path))

    

    active_step = active_task.get("current_step") if active_task else None

    

    return {

        "video_id": video_id,

        "overall_status": video.status,

        "overall_progress": video.progress,

        "current_step": video.current_step,

        "active_task": active_task,

        "steps": {

            "audio": {

                "status": "completed" if has_vocal else "ready",

                "has_vocal": has_vocal,

                "has_bgm": has_bgm,

                "vocal_path": video.extracted_vocal_path,

                "bgm_path": video.background_music_path

            },

            "transcript": {

                "status": "processing" if active_step == "transcript" 

                          else ("completed" if has_transcript else ("ready" if has_vocal else "locked")),

                "segment_count": transcript_count,

                "transcript_path": video.transcript_path

            },

            "translation": {

                "status": "processing" if active_step == "translation" 

                          else ("completed" if has_translation else ("ready" if has_transcript else "locked")),

                "segment_count": translation_count,

                "target_language": video.target_language

            },

            "subtitle": {

                "status": "completed" if has_subtitle else ("ready" if has_translation else "locked"),

                "subtitle_path": video.subtitle_path

            },

            "dubbing": {

                "status": "processing" if active_step in ("dubbing", "tts") 

                          else ("completed" if has_dubbing else ("ready" if has_translation else "locked")),

                "dubbed_audio_path": video.dubbed_audio_path

            },

            "export": {

                "status": "processing" if active_step in ("export", "dub") 

                          else ("completed" if has_export else ("ready" if (has_subtitle or has_dubbing) else "locked")),

                "output_path": video.output_path

            }

        }

    }





@router.get("/{video_id}/transcription")

async def get_transcription(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get the transcript with timestamped segments and speaker labels, with canonical path and DB recovery."""

    from app.models import TranscriptSegment, SpeakerProfile

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    # If video is fresh upload and not started, transcription is not available

    if video.status == VideoStatus.UPLOADED.value and not db.query(TranscriptSegment).filter(TranscriptSegment.video_id == video_id).count():

        return {

            "video_id": video_id,

            "status": "not_available",

            "message": "Transcription not available yet"

        }



    transcript_file = None

    if video.transcript_path and os.path.exists(video.transcript_path):

        transcript_file = Path(video.transcript_path)

    else:

        # Check canonical directories

        alt_path1 = OUTPUT_DIR / f"transcript_{video_id}" / "transcript.json"

        alt_path2 = OUTPUT_DIR / f"video_{video_id}" / "transcript.json"

        if alt_path1.exists():

            transcript_file = alt_path1

            video.transcript_path = str(alt_path1)

            db.commit()

        elif alt_path2.exists():

            transcript_file = alt_path2

            video.transcript_path = str(alt_path2)

            db.commit()



    # If file not on disk, check DB transcript_segments and reconstruct!

    if not transcript_file or not transcript_file.exists():

        try:

            from app.models import TranscriptSegment, SpeakerProfile

            t_segs = db.query(TranscriptSegment).filter(TranscriptSegment.video_id == video_id).order_by(TranscriptSegment.sequence).all()

            if t_segs:

                canonical_dir = OUTPUT_DIR / f"transcript_{video_id}"

                canonical_dir.mkdir(parents=True, exist_ok=True)

                transcript_file = canonical_dir / "transcript.json"

                speakers = db.query(SpeakerProfile).filter(SpeakerProfile.video_id == video_id).all()

                spk_dict = {s.id: s.speaker_label for s in speakers}

                rebuilt_segs = [

                    {

                        "start": s.start_time,

                        "end": s.end_time,

                        "text": s.original_text,

                        "speaker": spk_dict.get(s.speaker_id, "SPEAKER_01"),

                        "confidence": s.confidence or 1.0

                    }

                    for s in t_segs

                ]

                with open(transcript_file, 'w', encoding='utf-8') as f:

                    json.dump({"language": t_segs[0].language or "en", "segments": rebuilt_segs}, f, indent=2, ensure_ascii=False)

                video.transcript_path = str(transcript_file)

                db.commit()

        except Exception as dbe:

            logger.warning(f"Could not reconstruct transcript from DB: {dbe}")



    if not transcript_file or not transcript_file.exists():

        return {

            "video_id": video_id,

            "status": "not_available",

            "message": "Transcription not available yet"

        }

    

    try:

        with open(transcript_file, 'r', encoding='utf-8') as f:

            transcript_data = json.load(f)

        

        speakers = db.query(SpeakerProfile).filter(SpeakerProfile.video_id == video_id).all()

        speaker_list = [

            {

                "id": s.id,

                "label": s.speaker_label,

                "language": s.language,

                "gender": s.gender

            }

            for s in speakers

        ]

        

        return {

            "video_id": video_id,

            "language": transcript_data.get("language"),

            "segments": transcript_data.get("segments", []),

            "speakers": speaker_list,

            "total_segments": len(transcript_data.get("segments", [])),

            "status": "available"

        }

    except Exception as e:

        raise HTTPException(500, f"Error reading transcript: {str(e)}")





@router.get("/{video_id}/transcription/{segment_id}")

async def get_transcript_segment(

    video_id: int,

    segment_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get one transcript segment with speaker info."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    if not video.transcript_path or not os.path.exists(video.transcript_path):

        raise HTTPException(404, "Transcript not found")

    

    try:

        with open(video.transcript_path, 'r', encoding='utf-8') as f:

            transcript_data = json.load(f)

        

        segments = transcript_data.get("segments", [])

        if segment_id < 0 or segment_id >= len(segments):

            raise HTTPException(404, "Segment not found")

        

        return segments[segment_id]

    except Exception as e:

        raise HTTPException(500, f"Error reading transcript: {str(e)}")





@router.put("/{video_id}/transcription")

async def update_transcription(

    video_id: int,

    updates: dict,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Edit/correct transcript text, timestamps, or speaker labels, supporting batch segments update."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    canonical_dir = OUTPUT_DIR / f"transcript_{video_id}"

    canonical_dir.mkdir(parents=True, exist_ok=True)

    canonical_transcript = canonical_dir / "transcript.json"



    transcript_path = video.transcript_path

    if (not transcript_path or not os.path.exists(transcript_path)) and canonical_transcript.exists():

        transcript_path = str(canonical_transcript)

        video.transcript_path = transcript_path



    if not transcript_path or not os.path.exists(transcript_path):

        raise HTTPException(404, "Transcript not found")

    

    try:

        with open(transcript_path, 'r', encoding='utf-8') as f:

            transcript_data = json.load(f)



        # Batch segments update (e.g. from Split or Merge)

        if "segments" in updates and isinstance(updates["segments"], list):

            new_segments = updates["segments"]

            transcript_data["segments"] = new_segments

            transcript_data["total_segments"] = len(new_segments)



            with open(transcript_path, 'w', encoding='utf-8') as f:

                json.dump(transcript_data, f, indent=2, ensure_ascii=False)

            if str(canonical_transcript) != str(transcript_path):

                with open(canonical_transcript, 'w', encoding='utf-8') as f:

                    json.dump(transcript_data, f, indent=2, ensure_ascii=False)



            # Sync DB transcript_segments table

            try:

                db.query(TranscriptSegment).filter(TranscriptSegment.video_id == video_id).delete()

                db.flush()



                # Get or create default speaker

                speaker_rec = db.query(SpeakerProfile).filter(SpeakerProfile.video_id == video_id).first()

                speaker_id = speaker_rec.id if speaker_rec else None



                for idx, seg in enumerate(new_segments):

                    db.add(TranscriptSegment(

                        video_id=video_id,

                        speaker_id=speaker_id,

                        sequence=idx + 1,

                        start_time=float(seg.get("start", 0.0)),

                        end_time=float(seg.get("end", 0.0)),

                        original_text=str(seg.get("text", "")).strip(),

                        language=transcript_data.get("language") or video.source_language or "en",

                        confidence=float(seg.get("confidence", 1.0)) if seg.get("confidence") is not None else 1.0,

                        created_at=datetime.utcnow(),

                        updated_at=datetime.utcnow()

                    ))

                db.commit()

            except Exception as dbe:

                logger.warning(f"Could not sync batch transcript_segments to DB: {dbe}")

                db.rollback()



            return {

                "video_id": video_id,

                "updated": True,

                "total_segments": len(new_segments),

                "message": "Transcript segments synchronized"

            }

        

        segment_id = updates.get("segment_id")

        if segment_id is None:

            raise HTTPException(400, "segment_id or segments required")

        

        segments = transcript_data.get("segments", [])

        if segment_id < 0 or segment_id >= len(segments):

            raise HTTPException(404, "Segment not found")

        

        if "text" in updates:

            segments[segment_id]["text"] = updates["text"]

        if "start" in updates:

            segments[segment_id]["start"] = updates["start"]

        if "end" in updates:

            segments[segment_id]["end"] = updates["end"]

        if "speaker" in updates:

            segments[segment_id]["speaker"] = updates["speaker"]

        

        with open(transcript_path, 'w', encoding='utf-8') as f:

            json.dump(transcript_data, f, indent=2, ensure_ascii=False)

        if str(canonical_transcript) != str(transcript_path) and canonical_transcript.exists():

            with open(canonical_transcript, 'w', encoding='utf-8') as f:

                json.dump(transcript_data, f, indent=2, ensure_ascii=False)



        # Update specific DB record if present

        try:

            t_segs = db.query(TranscriptSegment).filter(TranscriptSegment.video_id == video_id).order_by(TranscriptSegment.sequence).all()

            if segment_id < len(t_segs):

                if "text" in updates:

                    t_segs[segment_id].original_text = updates["text"]

                if "start" in updates:

                    t_segs[segment_id].start_time = float(updates["start"])

                if "end" in updates:

                    t_segs[segment_id].end_time = float(updates["end"])

                t_segs[segment_id].updated_at = datetime.utcnow()

                db.commit()

        except Exception as dbe:

            logger.warning(f"Could not update single transcript_segment in DB: {dbe}")

        

        return {

            "video_id": video_id,

            "segment_id": segment_id,

            "updated": True,

            "message": "Transcript updated"

        }

    except Exception as e:

        raise HTTPException(500, f"Error updating transcript: {str(e)}")





# ============================================================

# SPEAKER DIARIZATION

# ============================================================



@router.get("/{video_id}/speakers")

async def get_speakers(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get detected speakers with their segments."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    speakers = db.query(SpeakerProfile).filter(SpeakerProfile.video_id == video_id).all()

    

    return {

        "video_id": video_id,

        "speakers": [

            {

                "id": s.id,

                "label": s.speaker_label,

                "language": s.language,

                "gender": s.gender,

                "voice_sample_path": s.voice_sample_path

            }

            for s in speakers

        ],

        "count": len(speakers)

    }





@router.put("/{video_id}/speakers/{speaker_id}")

async def update_speaker(

    video_id: int,

    speaker_id: int,

    updates: dict,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Rename/update speaker information."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    speaker = db.query(SpeakerProfile).filter(

        SpeakerProfile.id == speaker_id,

        SpeakerProfile.video_id == video_id

    ).first()

    

    if not speaker:

        raise HTTPException(404, "Speaker not found")

    

    if "label" in updates:

        speaker.speaker_label = updates["label"]

    if "gender" in updates:

        speaker.gender = updates["gender"]

    if "language" in updates:

        speaker.language = updates["language"]

    

    db.commit()

    

    return {

        "speaker_id": speaker_id,

        "updated": True,

        "message": "Speaker updated"

    }





@router.get("/{video_id}/diarization")

async def get_diarization(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get speaker segments and timestamps."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    if not video.transcript_path or not os.path.exists(video.transcript_path):

        return {

            "video_id": video_id,

            "status": "not_available",

            "message": "Transcription not available"

        }

    

    try:

        with open(video.transcript_path, 'r', encoding='utf-8') as f:

            transcript_data = json.load(f)

        

        segments = transcript_data.get("segments", [])

        

        speaker_segments = {}

        for seg in segments:

            speaker = seg.get("speaker", "Unknown")

            if speaker not in speaker_segments:

                speaker_segments[speaker] = []

            speaker_segments[speaker].append(seg)

        

        return {

            "video_id": video_id,

            "speaker_segments": speaker_segments,

            "total_segments": len(segments),

            "status": "available"

        }

    except Exception as e:

        raise HTTPException(500, f"Error reading diarization: {str(e)}")





# ============================================================

# TRANSLATION

# ============================================================



@router.post("/{video_id}/translations")

def start_translation(

    video_id: int,

    response: Response,

    target_language: str = Query(..., description="Target language code (e.g., vi, en, fr)"),

    model: Optional[str] = Query(None, description="Translation model code (e.g. nllb_200_1.3b, nllb_200_3.3b, gpt_4o)"),

    sync: bool = Query(False, description="Run synchronously instead of dispatching to Celery worker"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Translate transcript into a target language (supports HTTP 202 Async & Sync)."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    if not video.transcript_path or not os.path.exists(video.transcript_path):

        raise HTTPException(400, "Transcript not available. Run transcription first")

    

    from app.core.languages import TARGET_LANGUAGE_MAP, SOURCE_LANGUAGE_MAP

    

    # Enforce AI credit deduction for translation from ai_models table

    config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

    if model and config:

        config.translation_model = model

        db.flush()

    trans_model = model or (config.translation_model if config and config.translation_model else "nllb_200_1.3b")

    validate_model_access(user_id, trans_model)

    # Check word quota before proceeding

    quota = get_user_effective_quota(user_id)

    rem_words = quota.get("words", {}).get("remaining_words", 0)

    if rem_words <= 0:

        raise HTTPException(

            status.HTTP_402_PAYMENT_REQUIRED,

            f"Không đủ hạn mức từ (word quota) để dịch thuật (còn lại: {rem_words} từ). Vui lòng nâng cấp gói."

        )

    

    try:

        with open(video.transcript_path, 'r', encoding='utf-8') as f:

            transcript_data = json.load(f)

        

        segments = transcript_data.get("segments", [])

        detected_lang = transcript_data.get("language", "en")



        # Enforce word quota deduction for tokenize-based subscription

        raw_words = TokenizerService.count_segments_words(segments)

        if raw_words <= 0:

            raw_words = TokenizerService.estimate_video_words(video.duration or 60.0)

        multiplier = get_model_word_multiplier(trans_model, default_multiplier=1)

        trans_words = raw_words * multiplier

        deduct_user_words(

            user_id=user_id,

            words_amount=trans_words,

            service_type="TRANSLATION",

            description=f"Translation ({trans_model}, {target_language}, {multiplier}x) for video #{video_id} ({trans_words} words)",

            video_id=video_id,

        )

        

        target_lang_clean = target_language.lower().strip()

        lang_config = TARGET_LANGUAGE_MAP.get(target_lang_clean)

        if not lang_config:

            raise HTTPException(400, f"Unsupported target language: {target_language}")



        # ============================================================

        # ASYNCHRONOUS CELERY DISPATCH (Default Mode: HTTP 202 Accepted)

        # ============================================================

        if not sync:

            from app.services.job_service import JobService

            from app.core.config import REDIS_URL

            import redis



            lock_key = f"lock:video:{video_id}:step:translate"

            r = None

            try:

                r = redis.Redis.from_url(REDIS_URL)

                acquired = r.set(lock_key, "active", nx=True, ex=1800)

                if not acquired:

                    refund_user_words(

                        user_id=user_id,

                        words_amount=trans_words,

                        reason=f"Duplicate translation request for video #{video_id}",

                        video_id=video_id,

                    )

                    raise HTTPException(

                        status.HTTP_409_CONFLICT,

                        "Translation task is already in progress for this video."

                    )

            except HTTPException:

                raise

            except Exception as re_err:

                logger.warning(f"Could not check Redis lock: {re_err}")



            try:

                job_service = JobService(db)

                job = job_service.create_job(

                    video_id=video_id,

                    triggered_by=user_id,

                    config={

                        "target_language": target_lang_clean,

                        "model": trans_model,

                        "words_needed": trans_words,

                        "mode": "single_step",

                        "step": "translation"

                    },

                    step="translation"

                )



                task = task_translate_step.delay(video_id, user_id, target_lang_clean, trans_model, str(job.id))

                job_cfg = job.config_json or {}

                if isinstance(job_cfg, str):

                    try:

                        job_cfg = json.loads(job_cfg)

                    except Exception:

                        job_cfg = {}

                job_cfg["celery_task_id"] = task.id

                job.config_json = job_cfg

                db.commit()



                response.status_code = status.HTTP_202_ACCEPTED

                return {

                    "video_id": video_id,

                    "job_id": str(job.id),

                    "celery_task_id": task.id,

                    "step": "translation",

                    "target_language": target_lang_clean,

                    "status": "processing",

                    "message": "Translation task dispatched to background worker"

                }

            except Exception as te:

                logger.error(f"Failed to dispatch Celery translation task for video {video_id}: {te}")

                if r:

                    try:

                        r.delete(lock_key)

                    except Exception:

                        pass

                refund_user_words(

                    user_id=user_id,

                    words_amount=trans_words,

                    reason=f"Failed to dispatch translation task for video #{video_id}",

                    video_id=video_id,

                )

                raise HTTPException(500, f"Failed to start async translation: {te}")



        # Fallback Synchronous Execution (only when sync=True)

        translation_service = TranslationService(model_name=trans_model)

        nllb_tgt = lang_config["nllb"]

        nllb_src = SOURCE_LANGUAGE_MAP.get(detected_lang, "eng_Latn")

        

        translated_segments = translation_service.translate_document(

            segments=segments,

            src_lang=nllb_src,

            tgt_lang=nllb_tgt,

            model=trans_model,

        )

        

        # Canonical persistent directory for video assets

        canonical_dir = OUTPUT_DIR / f"transcript_{video_id}"

        canonical_dir.mkdir(parents=True, exist_ok=True)

        translation_path = os.path.join(str(canonical_dir), f"translation_{target_lang_clean}.json")

        

        # Ensure video transcript_path is canonical

        canonical_transcript = canonical_dir / "transcript.json"

        if not canonical_transcript.exists() and video.transcript_path and os.path.exists(video.transcript_path):

            try:

                shutil.copy2(video.transcript_path, str(canonical_transcript))

            except Exception:

                pass

        if canonical_transcript.exists():

            video.transcript_path = str(canonical_transcript)

        

        video.target_language = target_lang_clean

        if config:

            config.target_language = target_lang_clean

        video.current_step = "translation"

        video.progress = max(int(video.progress or 0), 60)

        

        with open(translation_path, 'w', encoding='utf-8') as f:

            json.dump({

                "source_language": detected_lang,

                "target_language": target_lang_clean,

                "translation_model": trans_model,

                "segments": translated_segments

            }, f, indent=2, ensure_ascii=False)

        

        # Persist translated segments to database translation_segments

        try:

            from app.models import TranscriptSegment, TranslationSegment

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



        # Automatically pre-generate subtitle files (SRT, VTT, ASS) using translated_text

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



        db.commit()



        return {

            "video_id": video_id,

            "target_language": target_lang_clean,

            "source_language": detected_lang,

            "translation_model": trans_model,

            "segments": translated_segments,

            "total_segments": len(translated_segments),

            "status": "completed"

        }

    except Exception as e:

        raise HTTPException(500, f"Translation failed: {str(e)}")





@router.get("/{video_id}/translations")

async def list_translations(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """List available translations."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    possible_dirs = [

        OUTPUT_DIR / f"transcript_{video_id}",

        OUTPUT_DIR / f"video_{video_id}",

    ]

    if video.transcript_path and os.path.exists(os.path.dirname(video.transcript_path)):

        possible_dirs.append(Path(os.path.dirname(video.transcript_path)))

    

    translations = []

    seen_langs = set()

    if video.status != VideoStatus.UPLOADED.value:

        for p_dir in possible_dirs:

            if p_dir.exists():

                for file in os.listdir(p_dir):

                    if file.startswith("translation_") and file.endswith(".json"):

                        lang = file.replace("translation_", "").replace(".json", "").lower()

                        if lang not in seen_langs:

                            seen_langs.add(lang)

                            translations.append({

                                "language": lang,

                                "path": str(p_dir / file),

                                "size": os.path.getsize(str(p_dir / file))

                            })

    

    return {

        "video_id": video_id,

        "translations": translations,

        "count": len(translations)

    }





@router.get("/{video_id}/translations/{language}")

async def get_translation(

    video_id: int,

    language: str,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get translation for a specific language, with canonical path and DB recovery."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    lang_clean = language.lower().strip()



    if video.status == VideoStatus.UPLOADED.value:

        raise HTTPException(404, f"Translation for language '{language}' not found (video is not translated yet)")

    

    # 1. Search in canonical directories

    possible_dirs = [

        OUTPUT_DIR / f"transcript_{video_id}",

        OUTPUT_DIR / f"video_{video_id}",

    ]

    if video.transcript_path and os.path.exists(os.path.dirname(video.transcript_path)):

        possible_dirs.append(Path(os.path.dirname(video.transcript_path)))

        

    for p_dir in possible_dirs:

        trans_file = p_dir / f"translation_{lang_clean}.json"

        if trans_file.exists():

            try:

                with open(trans_file, 'r', encoding='utf-8') as f:

                    return json.load(f)

            except Exception as e:

                logger.warning(f"Error reading {trans_file}: {e}")

                

    # 2. Reconstruct from DB translation_segments if file on disk was lost

    try:

        with db.conn.cursor() as cur:

            cur.execute("""

                SELECT ts.edited_text, ts.translated_text, tr.original_text, tr.start_time, tr.end_time

                FROM translation_segments ts

                JOIN transcript_segments tr ON ts.transcript_segment_id = tr.id

                WHERE tr.video_id = %s AND ts.target_language = %s

                ORDER BY tr.sequence

            """, (video_id, lang_clean))

            rows = cur.fetchall()

        if rows:

            rebuilt_segments = [

                {

                    "start": start_time,

                    "end": end_time,

                    "text": original_text,

                    "translated_text": edited_text or translated_text or original_text,

                }

                for edited_text, translated_text, original_text, start_time, end_time in rows

            ]

            canonical_dir = OUTPUT_DIR / f"transcript_{video_id}"

            canonical_dir.mkdir(parents=True, exist_ok=True)

            cache_file = canonical_dir / f"translation_{lang_clean}.json"

            result_data = {

                "source_language": video.source_language or "en",

                "target_language": lang_clean,

                "segments": rebuilt_segments,

                "total_segments": len(rebuilt_segments)

            }

            with open(cache_file, 'w', encoding='utf-8') as f:

                json.dump(result_data, f, indent=2, ensure_ascii=False)

            return result_data

    except Exception as dbe:

        logger.warning(f"Could not reconstruct translation from DB: {dbe}")

    

    raise HTTPException(404, f"Translation for language '{language}' not found")





@router.put("/{video_id}/translations/{language}")

async def update_translation(

    video_id: int,

    language: str,

    updates: dict,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Edit/correct translated segments."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    lang_clean = language.lower().strip()

    

    canonical_dir = OUTPUT_DIR / f"transcript_{video_id}"

    canonical_dir.mkdir(parents=True, exist_ok=True)

    translation_path = canonical_dir / f"translation_{lang_clean}.json"

    

    if not translation_path.exists():

        # Check alternate

        alt_path = (Path(os.path.dirname(video.transcript_path)) / f"translation_{lang_clean}.json") if video.transcript_path else None

        if alt_path and alt_path.exists():

            translation_path = alt_path

        else:

            raise HTTPException(404, f"Translation for language '{language}' not found")

    

    try:

        with open(translation_path, 'r', encoding='utf-8') as f:

            translation_data = json.load(f)

        

        if "segments" in updates and isinstance(updates["segments"], list):

            segments = updates["segments"]

            translation_data["segments"] = segments

            translation_data["total_segments"] = len(segments)

            with open(translation_path, 'w', encoding='utf-8') as f:

                json.dump(translation_data, f, indent=2, ensure_ascii=False)

            

            # 1. Also synchronize transcript.json so source segments stay 1:1 aligned

            try:

                canonical_transcript = canonical_dir / "transcript.json"

                target_transcript_paths = [canonical_transcript]

                if video.transcript_path and os.path.exists(video.transcript_path):

                    alt_trans = Path(video.transcript_path)

                    if alt_trans.resolve() != canonical_transcript.resolve():

                        target_transcript_paths.append(alt_trans)



                t_data = None

                for tp in target_transcript_paths:

                    if tp.exists():

                        try:

                            with open(tp, 'r', encoding='utf-8') as tf:

                                t_data = json.load(tf)

                            break

                        except Exception:

                            pass

                

                if t_data is None:

                    t_data = {

                        "video_id": video_id,

                        "language": video.source_language or "en",

                        "segments": [],

                        "total_segments": 0,

                    }



                # Construct updated transcript segments preserving source text, speaker, and timestamps

                new_transcript_segs = []

                for seg in segments:

                    new_transcript_segs.append({

                        "start": float(seg.get("start", 0.0)),

                        "end": float(seg.get("end", 0.0)),

                        "text": str(seg.get("text", "")).strip(),

                        "speaker": seg.get("speaker") or "SPEAKER_01",

                        "confidence": float(seg.get("confidence", 1.0)) if seg.get("confidence") is not None else 1.0

                    })

                t_data["segments"] = new_transcript_segs

                t_data["total_segments"] = len(new_transcript_segs)



                for tp in target_transcript_paths:

                    with open(tp, 'w', encoding='utf-8') as tf:

                        json.dump(t_data, tf, indent=2, ensure_ascii=False)

            except Exception as te:

                logger.warning(f"Could not synchronize transcript.json on translation batch update: {te}")



            # 2. Synchronize PostgreSQL database tables (transcript_segments & translation_segments)

            try:

                from app.models import TranscriptSegment, TranslationSegment, SpeakerProfile

                # Deleting transcript_segments will cascade delete translation_segments due to FK

                db.query(TranscriptSegment).filter(TranscriptSegment.video_id == video_id).delete()

                db.flush()



                speaker_rec = db.query(SpeakerProfile).filter(SpeakerProfile.video_id == video_id).first()

                speaker_id = speaker_rec.id if speaker_rec else None



                for idx, seg in enumerate(segments):

                    t_seg = TranscriptSegment(

                        video_id=video_id,

                        speaker_id=speaker_id,

                        sequence=idx + 1,

                        start_time=float(seg.get("start", 0.0)),

                        end_time=float(seg.get("end", 0.0)),

                        original_text=str(seg.get("text", "")).strip(),

                        language=video.source_language or "en",

                        confidence=float(seg.get("confidence", 1.0)) if seg.get("confidence") is not None else 1.0,

                        created_at=datetime.utcnow(),

                        updated_at=datetime.utcnow()

                    )

                    db.add(t_seg)

                    db.flush()



                    db.add(TranslationSegment(

                        transcript_segment_id=t_seg.id,

                        target_language=lang_clean,

                        translated_text=str(seg.get("translated_text", "")).strip(),

                        edited_text=str(seg.get("translated_text", "")).strip(),

                        translation_model=translation_data.get("translation_model") or "google",

                        created_at=datetime.utcnow(),

                        updated_at=datetime.utcnow()

                    ))

                db.commit()

                logger.info(f"Synchronized {len(segments)} segments to DB for video #{video_id}")

            except Exception as dbe:

                logger.warning(f"Could not sync batch translation to DB: {dbe}")

                db.rollback()



            # 3. Sync subtitle files immediately

            try:

                from app.services.pipeline_steps import _load_subtitle_config

                sub_cfg = _load_subtitle_config(video_id, lang_clean, video=video, db=db)

                subtitle_service = SubtitleService()

                subtitle_service.save_all_subtitles(

                    segments=segments,

                    base_dir=str(canonical_dir),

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

            except Exception as se:

                logger.warning(f"Could not re-generate subtitles on batch update: {se}")



            return {

                "video_id": video_id,

                "language": lang_clean,

                "updated": True,

                "total_segments": len(segments),

                "message": "Translation and transcript segments synchronized successfully"

            }



        segment_id = updates.get("segment_id")

        if segment_id is None:

            raise HTTPException(400, "segment_id or segments required")

        

        segments = translation_data.get("segments", [])

        if segment_id < 0 or segment_id >= len(segments):

            raise HTTPException(404, "Segment not found")

        

        new_text = updates.get("translated_text", "")

        if "translated_text" in updates:

            segments[segment_id]["translated_text"] = new_text

        

        with open(translation_path, 'w', encoding='utf-8') as f:

            json.dump(translation_data, f, indent=2, ensure_ascii=False)



        # Also update DB translation_segments and re-generate subtitle files

        try:

            from app.models import TranscriptSegment, TranslationSegment

            t_segs = db.query(TranscriptSegment).filter(TranscriptSegment.video_id == video_id).order_by(TranscriptSegment.sequence).all()

            if segment_id < len(t_segs):

                t_seg_id = t_segs[segment_id].id

                ts_rec = db.query(TranslationSegment).filter(

                    TranslationSegment.transcript_segment_id == t_seg_id,

                    TranslationSegment.target_language == lang_clean

                ).first()

                if ts_rec:

                    ts_rec.edited_text = new_text

                    ts_rec.updated_at = datetime.utcnow()

                    db.commit()

        except Exception as dbe:

            logger.warning(f"Could not update DB translation segment: {dbe}")



        # Update subtitles immediately with edited translation

        try:

            from app.services.pipeline_steps import _load_subtitle_config

            sub_cfg = _load_subtitle_config(video_id, lang_clean, video=video, db=db)

            subtitle_service = SubtitleService()

            subtitle_service.save_all_subtitles(

                segments=segments,

                base_dir=str(canonical_dir),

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

        except Exception:

            pass

        

        return {

            "video_id": video_id,

            "language": lang_clean,

            "segment_id": segment_id,

            "updated": True,

            "message": "Translation updated and subtitles synchronized"

        }

    except Exception as e:

        raise HTTPException(500, f"Error updating translation: {str(e)}")





@router.delete("/{video_id}/translations/{language}")

async def delete_translation(

    video_id: int,

    language: str,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Delete a generated translation."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    translation_dir = os.path.dirname(video.transcript_path) if video.transcript_path else None

    if not translation_dir:

        raise HTTPException(404, "Translation directory not found")

    

    translation_path = os.path.join(translation_dir, f"translation_{language}.json")

    if not os.path.exists(translation_path):

        raise HTTPException(404, f"Translation for language '{language}' not found")

    

    os.remove(translation_path)

    

    return {

        "video_id": video_id,

        "language": language,

        "deleted": True,

        "message": f"Translation for language '{language}' deleted"

    }





# ============================================================

# SUBTITLE GENERATION

# ============================================================



@router.post("/{video_id}/subtitles")

async def generate_subtitles(

    video_id: int,

    language: str = Query(..., description="Language for subtitles"),

    format: str = Query("srt", description="Subtitle format: srt, vtt, ass"),

    font_size: int = Query(20, description="Font size for subtitles"),

    position: str = Query("bottom", description="Subtitle position: bottom, top, middle"),

    font_name: str = Query("Arial", description="Font name for subtitles"),

    primary_color: str = Query("#FFFFFF", description="Text color in hex"),

    outline_color: str = "#000000",

    max_lines: int = Query(2, description="Max lines: 1, 2, or 0 (unlimited)"),

    effect: str = Query("none", description="Effect: none, fade, pop, slide, karaoke"),

    aspect_ratio: Optional[str] = Query(None, description="Video aspect ratio: 16:9, 9:16, 1:1, 4:3"),

    alignment: str = Query("center", description="Subtitle alignment: left, center, right, justify"),

    position_y: Optional[float] = Query(None, description="Subtitle vertical position in percentage: 5-95"),

    line_spacing: Optional[float] = Query(1.2, description="Line spacing multiplier: 1.0-2.0"),

    bilingual: bool = Query(False, description="Generate bilingual dual-line subtitles"),

    body: Optional[dict] = Body(None),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Generate subtitles from translation with formatting, colors, line limits, and animation effects."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    lang_clean = language.lower().strip()

    

    canonical_dir = OUTPUT_DIR / f"transcript_{video_id}"

    canonical_dir.mkdir(parents=True, exist_ok=True)

    translation_dir = str(canonical_dir)

    

    # Check if custom segments were supplied in request body

    custom_segments = body.get("segments") if body else None

    if custom_segments and isinstance(custom_segments, list) and len(custom_segments) > 0:

        segments = custom_segments

        text_key = "translated_text"

        for s in segments:

            if not s.get("translated_text") and s.get("text"):

                s["translated_text"] = s["text"]

        # Persist custom segments to translation_{language}.json

        translation_path = canonical_dir / f"translation_{lang_clean}.json"

        try:

            with open(translation_path, 'w', encoding='utf-8') as f:

                json.dump({

                    "video_id": video_id,

                    "source_language": video.source_language or "en",

                    "target_language": lang_clean,

                    "segments": segments

                }, f, indent=2, ensure_ascii=False)

        except Exception as save_err:

            logger.warning(f"Could not persist custom segments: {save_err}")

    else:

        # Load from canonical translation file first

        translation_path = canonical_dir / f"translation_{lang_clean}.json"

        alt_translation_path = (Path(os.path.dirname(video.transcript_path)) / f"translation_{lang_clean}.json") if video.transcript_path else None

        

        target_found_path = None

        if translation_path.exists():

            target_found_path = translation_path

        elif alt_translation_path and alt_translation_path.exists():

            target_found_path = alt_translation_path



        if target_found_path:

            with open(target_found_path, 'r', encoding='utf-8') as f:

                data = json.load(f)

                segments = data.get("segments", [])

                text_key = "translated_text"

        else:

            # Check DB translation_segments fallback

            t_rows = None

            try:

                with db.conn.cursor() as cur:

                    cur.execute("""

                        SELECT ts.edited_text, ts.translated_text, tr.original_text, tr.start_time, tr.end_time

                        FROM translation_segments ts

                        JOIN transcript_segments tr ON ts.transcript_segment_id = tr.id

                        WHERE tr.video_id = %s AND ts.target_language = %s

                        ORDER BY tr.sequence

                    """, (video_id, lang_clean))

                    t_rows = cur.fetchall()

            except Exception as e:

                logger.warning(f"Error querying DB for export_subtitles: {e}")

                t_rows = None



            if t_rows:

                segments = [

                    {

                        "start": start_time,

                        "end": end_time,

                        "text": original_text,

                        "translated_text": edited_text or translated_text or original_text,

                        "speaker": "SPEAKER_01"

                    }

                    for edited_text, translated_text, original_text, start_time, end_time in t_rows

                ]

                text_key = "translated_text"

            elif video.transcript_path and os.path.exists(video.transcript_path):

                with open(video.transcript_path, 'r', encoding='utf-8') as f:

                    data = json.load(f)

                    segments = data.get("segments", [])

                    text_key = "text"

            else:

                segments = []

                text_key = "translated_text"

    

    subtitle_service = SubtitleService()

    if body and body.get("auto_split_chunks"):

        segments = subtitle_service.split_long_segments(segments)

    subtitle_path = os.path.join(translation_dir, f"subtitles_{lang_clean}.{format}")

    

    try:

        # Detect aspect ratio and video dimensions for optimal subtitle sizing & margins

        b = body or {}

        req_aspect = b.get("aspect_ratio") or b.get("aspectRatio") or aspect_ratio

        video_width = None

        video_height = None

        detected_aspect = "16:9"

        is_portrait = False

        try:

            import subprocess

            source_file = video.original_path

            if not source_file or not os.path.exists(source_file):

                for f in UPLOAD_DIR.glob(f"{video_id}_*"):

                    if f.exists():

                        source_file = str(f)

                        break

            if source_file and os.path.exists(source_file):

                cmd = ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=width,height', '-of', 'csv=p=0', str(source_file)]

                probe = subprocess.run(cmd, capture_output=True, text=True, timeout=5)

                if probe.returncode == 0 and probe.stdout.strip():

                    parts = probe.stdout.strip().split(',')

                    if len(parts) >= 2:

                        video_width = int(parts[0])

                        video_height = int(parts[1])

                        ratio = float(video_width) / float(video_height)

                        if 0.9 <= ratio <= 1.1:

                            detected_aspect = "1:1"

                        elif ratio <= 0.65:

                            detected_aspect = "9:16"

                        elif ratio <= 0.85:

                            detected_aspect = "4:5"

                        elif 1.25 <= ratio <= 1.45:

                            detected_aspect = "4:3"

                        is_portrait = (ratio < 1.0)

        except Exception:

            pass



        raw_font = str(b.get("font_name") or b.get("fontName") or font_name or "Montserrat")

        final_font_name = SubtitleService.resolve_font_for_script(raw_font, lang_clean)

        final_font_size = int(b.get("font_size") or b.get("fontSize") or font_size or 22)

        final_primary_color = str(b.get("primary_color") or b.get("primaryColor") or primary_color or "#FFFFFF")

        final_outline_color = str(b.get("outline_color") or b.get("outlineColor") or outline_color or "#000000")

        final_max_lines = int(b.get("max_lines") if b.get("max_lines") is not None else b.get("maxLines") if b.get("maxLines") is not None else max_lines)

        final_effect = str(b.get("effect") or effect or "pop")

        final_position = str(b.get("position") or position or "bottom")

        final_format = str(b.get("format") or format or "ass")

        final_aspect = str(req_aspect or detected_aspect)

        final_alignment = str(b.get("alignment") or alignment or "center")

        raw_pos_y = b.get("position_y") if b.get("position_y") is not None else b.get("positionY") if b.get("positionY") is not None else position_y

        try:

            final_position_y = float(raw_pos_y) if raw_pos_y is not None else 84.0

        except (ValueError, TypeError):

            final_position_y = 84.0

        raw_spacing = b.get("line_spacing") if b.get("line_spacing") is not None else b.get("lineSpacing") if b.get("lineSpacing") is not None else line_spacing

        try:

            final_line_spacing = float(raw_spacing) if raw_spacing is not None else 1.2

        except (ValueError, TypeError):

            final_line_spacing = 1.2

        final_bilingual = bool(b.get("bilingual") if b.get("bilingual") is not None else bilingual)



        # Save all 3 formats (srt, vtt, ass) using translated_text

        paths = subtitle_service.save_all_subtitles(

            segments=segments,

            base_dir=translation_dir,

            language=lang_clean,

            text_key=text_key,

            font_size=final_font_size,

            position=final_position,

            font_name=final_font_name,

            primary_color=final_primary_color,

            outline_color=final_outline_color,

            max_lines=final_max_lines,

            effect=final_effect,

            is_portrait=is_portrait,

            aspect_ratio=final_aspect,

            video_width=video_width,

            video_height=video_height,

            auto_split=True,

            alignment=final_alignment,

            position_y=final_position_y,

            line_spacing=final_line_spacing,

            bilingual=final_bilingual,

        )

        subtitle_path = paths.get(final_format, subtitle_path)

        video.subtitle_path = subtitle_path

        video.target_language = lang_clean

        video.current_step = "subtitle"

        video.progress = max(int(video.progress or 0), 75)



        # Invalidate any previously rendered dubbed video since subtitles were just modified

        video.output_path = None

        video.status = VideoStatus.PROCESSING.value

        try:

            db.query(VideoRenderOutput).filter(

                VideoRenderOutput.video_id == video_id,

            ).delete()

        except Exception as vro_err:

            logger.warning(f"Could not clear stale render outputs on subtitle update: {vro_err}")



        sub_config = {

            "language": lang_clean,

            "format": final_format,

            "font_size": final_font_size,

            "fontSize": final_font_size,

            "position": final_position,

            "font_name": final_font_name,

            "fontName": final_font_name,

            "primary_color": final_primary_color,

            "primaryColor": final_primary_color,

            "outline_color": final_outline_color,

            "outlineColor": final_outline_color,

            "max_lines": final_max_lines,

            "maxLines": final_max_lines,

            "effect": final_effect,

            "aspect_ratio": final_aspect,

            "aspectRatio": final_aspect,

            "alignment": final_alignment,

            "position_y": final_position_y,

            "positionY": final_position_y,

            "line_spacing": final_line_spacing,

            "lineSpacing": final_line_spacing,

        }



        config_path = canonical_dir / f"subtitle_config_{lang_clean}.json"

        try:

            with open(config_path, "w", encoding="utf-8") as cf:

                json.dump(sub_config, cf, ensure_ascii=False, indent=2)

        except Exception as e:

            logger.warning(f"Failed to write subtitle config file: {e}")



        current_snap = dict(getattr(video, "snapshot_data", None) or {})

        current_snap["subtitle_config"] = sub_config

        if "subtitle_mask" in b:

            current_snap["subtitle_mask"] = b["subtitle_mask"]

        if "overlay_config" in b:

            current_snap["overlay_config"] = b["overlay_config"]

        video.snapshot_data = current_snap

        db.commit()

        

        with open(subtitle_path, 'r', encoding='utf-8') as f:

            content = f.read()



        return {

            "video_id": video_id,

            "language": lang_clean,

            "format": format,

            "font_size": font_size,

            "position": position,

            "font_name": font_name,

            "primary_color": primary_color,

            "outline_color": outline_color,

            "max_lines": max_lines,

            "effect": effect,

            "aspect_ratio": final_aspect,

            "alignment": final_alignment,

            "position_y": final_position_y,

            "line_spacing": final_line_spacing,

            "segments_count": len(segments),

            "path": subtitle_path,

            "content": content,

            "config": sub_config,

            "status": "completed",

            "message": f"Subtitles generated in {format} format with {effect} effect"

        }

    except Exception as e:

        raise HTTPException(500, f"Subtitle generation failed: {str(e)}")





@router.get("/{video_id}/subtitles/{language}/segments")

async def get_subtitle_segments(

    video_id: int,

    language: str,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get structured subtitle segments list for the subtitle editor, prioritizing translated segments."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    lang_clean = language.lower().strip()

    

    possible_dirs = [

        OUTPUT_DIR / f"transcript_{video_id}",

        OUTPUT_DIR / f"video_{video_id}",

    ]

    if video.transcript_path and os.path.exists(os.path.dirname(video.transcript_path)):

        possible_dirs.append(Path(os.path.dirname(video.transcript_path)))

        

    segments = []

    has_translation = False

    

    # 1. Search for translation_{lang}.json

    for p_dir in possible_dirs:

        trans_file = p_dir / f"translation_{lang_clean}.json"

        if trans_file.exists():

            try:

                with open(trans_file, "r", encoding="utf-8") as f:

                    data = json.load(f)

                    raw = data.get("segments", [])

                    segments = [

                        {

                            "start": s.get("start", 0),

                            "end": s.get("end", 0),

                            "text": s.get("text", ""),

                            "translated_text": s.get("translated_text") or s.get("text", ""),

                            "speaker": s.get("speaker", "SPEAKER_01")

                        }

                        for s in raw

                    ]

                    has_translation = True

                    break

            except Exception as e:

                logger.warning(f"Error reading {trans_file}: {e}")



    # 2. If not on disk, check DB translation_segments

    if not has_translation:

        try:

            with db.conn.cursor() as cur:

                cur.execute("""

                    SELECT ts.edited_text, ts.translated_text, tr.original_text, tr.start_time, tr.end_time

                    FROM translation_segments ts

                    JOIN transcript_segments tr ON ts.transcript_segment_id = tr.id

                    WHERE tr.video_id = %s AND ts.target_language = %s

                    ORDER BY tr.sequence

                """, (video_id, lang_clean))

                rows = cur.fetchall()

            if rows:

                for edited_text, translated_text, original_text, start_time, end_time in rows:

                    segments.append({

                        "start": start_time,

                        "end": end_time,

                        "text": original_text,

                        "translated_text": edited_text or translated_text or original_text,

                        "speaker": "SPEAKER_01"

                    })

                has_translation = True

        except Exception as dbe:

            logger.warning(f"Could not query DB translation segments: {dbe}")



    # 3. If still no translation, and target equals detected source, allow original transcript

    detected_source = (video.source_language or "en").lower().strip()

    if not has_translation and (detected_source == lang_clean or lang_clean in ("source", "original")):

        transcript_file = None

        for p_dir in possible_dirs:

            tf = p_dir / "transcript.json"

            if tf.exists():

                transcript_file = tf

                break

        if transcript_file and transcript_file.exists():

            with open(transcript_file, "r", encoding="utf-8") as f:

                data = json.load(f)

                segments = [

                    {

                        "start": s.get("start", 0),

                        "end": s.get("end", 0),

                        "text": s.get("text", ""),

                        "translated_text": s.get("text", ""),

                        "speaker": s.get("speaker", "SPEAKER_01")

                    }

                    for s in data.get("segments", [])

                ]

                has_translation = True



    # Read saved subtitle config if available

    sub_config = None

    for p_dir in possible_dirs:

        cfg_file = p_dir / f"subtitle_config_{lang_clean}.json"

        if cfg_file.exists():

            try:

                with open(cfg_file, "r", encoding="utf-8") as cf:

                    sub_config = json.load(cf)

                    break

            except Exception:

                pass



    snap = getattr(video, "snapshot_data", None) or {}

    if not sub_config:

        sub_config = snap.get("subtitle_config")

    elif snap.get("subtitle_config"):

        sub_config = {**sub_config, **snap.get("subtitle_config")}



    # Normalize sub_config so frontend can access both snake_case and camelCase

    normalized_cfg = None

    if sub_config and isinstance(sub_config, dict):

        normalized_cfg = dict(sub_config)

        aliases = [

            ("font_size", "fontSize"),

            ("font_name", "fontName"),

            ("primary_color", "primaryColor"),

            ("outline_color", "outlineColor"),

            ("max_lines", "maxLines"),

            ("aspect_ratio", "aspectRatio"),

            ("position_y", "positionY"),

            ("position_x", "positionX"),

            ("line_spacing", "lineSpacing"),

        ]

        for snake, camel in aliases:

            if snake in normalized_cfg and camel not in normalized_cfg:

                normalized_cfg[camel] = normalized_cfg[snake]

            elif camel in normalized_cfg and snake not in normalized_cfg:

                normalized_cfg[snake] = normalized_cfg[camel]



    return {

        "video_id": video_id,

        "language": lang_clean,

        "segments": segments,

        "count": len(segments),

        "has_translation": has_translation,

        "config": normalized_cfg,

        "subtitle_mask": snap.get("subtitle_mask"),

        "overlay_config": snap.get("overlay_config"),

    }







@router.put("/{video_id}/subtitles/{language}/segments")

async def update_subtitle_segments(

    video_id: int,

    language: str,

    body: Dict[str, Any] = Body(...),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """

    Save and update subtitle segments directly from the Subtitle Studio / Video Editor.

    Does NOT deduct quota (editing is free).

    Automatically regenerates SRT, VTT, and ASS files with current segments.

    """

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    lang_clean = language.lower().strip()

    segments = body.get("segments", [])

    if not isinstance(segments, list):

        raise HTTPException(400, "Invalid segments payload, must be a list")



    canonical_dir = OUTPUT_DIR / f"transcript_{video_id}"

    canonical_dir.mkdir(parents=True, exist_ok=True)

    translation_dir = str(canonical_dir)



    # 1. Save updated segments to translation_{language}.json

    translation_path = os.path.join(translation_dir, f"translation_{lang_clean}.json")

    try:

        with open(translation_path, "w", encoding="utf-8") as f:

            json.dump({

                "video_id": video_id,

                "source_language": video.source_language or "en",

                "target_language": lang_clean,

                "segments": segments

            }, f, indent=2, ensure_ascii=False)

    except Exception as e:

        logger.error(f"Failed to persist segments to {translation_path}: {e}")

        raise HTTPException(500, f"Failed to save segments: {str(e)}")



    # 2. Re-generate all subtitle formats (SRT, VTT, ASS)

    subtitle_service = SubtitleService()

    style_params = body.get("style") or {}



    # Load existing subtitle config as base so partial updates never wipe styles

    existing_cfg = {}

    cfg_file = canonical_dir / f"subtitle_config_{lang_clean}.json"

    if cfg_file.exists():

        try:

            with open(cfg_file, "r", encoding="utf-8") as cf:

                existing_cfg = json.load(cf)

        except Exception:

            pass

    if not existing_cfg:

        snap_cfg = (getattr(video, "snapshot_data", None) or {}).get("subtitle_config", {})

        if isinstance(snap_cfg, dict):

            existing_cfg = snap_cfg



    def get_style_val(snake_k, camel_k, default_val):

        val = style_params.get(snake_k)

        if val is None:

            val = style_params.get(camel_k)

        if val is None:

            val = existing_cfg.get(snake_k)

        if val is None:

            val = existing_cfg.get(camel_k)

        return val if val is not None else default_val



    font_size = int(get_style_val("font_size", "fontSize", 22))

    position = str(get_style_val("position", "position", "bottom"))

    font_name = str(get_style_val("font_name", "fontName", "Montserrat"))

    primary_color = str(get_style_val("primary_color", "primaryColor", "#FFFFFF"))

    outline_color = str(get_style_val("outline_color", "outlineColor", "#000000"))

    max_lines = int(get_style_val("max_lines", "maxLines", 2))

    effect = str(get_style_val("effect", "effect", "pop"))

    aspect_ratio = str(get_style_val("aspect_ratio", "aspectRatio", "16:9"))

    alignment = str(get_style_val("alignment", "alignment", "center"))

    raw_pos_y = get_style_val("position_y", "positionY", 84)

    try:

        position_y = float(raw_pos_y) if raw_pos_y is not None else 84.0

    except (ValueError, TypeError):

        position_y = 84.0

    raw_pos_x = get_style_val("position_x", "positionX", 50)

    try:

        position_x = float(raw_pos_x) if raw_pos_x is not None else 50.0

    except (ValueError, TypeError):

        position_x = 50.0

    raw_spacing = get_style_val("line_spacing", "lineSpacing", 1.2)

    try:

        line_spacing = float(raw_spacing) if raw_spacing is not None else 1.2

    except (ValueError, TypeError):

        line_spacing = 1.2



    norm_config = {

        "language": lang_clean,

        "format": str(get_style_val("format", "format", "ass")),

        "font_size": font_size,

        "fontSize": font_size,

        "position": position,

        "font_name": font_name,

        "fontName": font_name,

        "primary_color": primary_color,

        "primaryColor": primary_color,

        "outline_color": outline_color,

        "outlineColor": outline_color,

        "max_lines": max_lines,

        "maxLines": max_lines,

        "effect": effect,

        "aspect_ratio": aspect_ratio,

        "aspectRatio": aspect_ratio,

        "alignment": alignment,

        "position_y": position_y,

        "positionY": position_y,

        "position_x": position_x,

        "positionX": position_x,

        "line_spacing": line_spacing,

        "lineSpacing": line_spacing,

        "bilingual": bool(get_style_val("bilingual", "bilingual", False)),

        "enabled": bool(get_style_val("enabled", "enabled", True)),

    }



    snap = dict(getattr(video, "snapshot_data", None) or {})

    try:

        paths = subtitle_service.save_all_subtitles(

            segments=segments,

            base_dir=translation_dir,

            language=lang_clean,

            text_key="translated_text",

            font_size=font_size,

            position=position,

            font_name=font_name,

            primary_color=primary_color,

            outline_color=outline_color,

            max_lines=max_lines,

            effect=effect,

            aspect_ratio=aspect_ratio,

            alignment=alignment,

            position_y=position_y,

            line_spacing=line_spacing,

        )

        if "ass" in paths:

            video.subtitle_path = paths["ass"]

        elif "srt" in paths:

            video.subtitle_path = paths["srt"]

        video.target_language = lang_clean



        # Persist NLE Editor overlay, mask, and style config to video.snapshot_data & file

        if "subtitle_mask" in body:

            snap["subtitle_mask"] = body["subtitle_mask"]

        if "overlay_config" in body:

            snap["overlay_config"] = body["overlay_config"]

        snap["subtitle_config"] = norm_config

        video.snapshot_data = snap



        # Save config file

        try:

            with open(canonical_dir / f"subtitle_config_{lang_clean}.json", "w", encoding="utf-8") as cf:

                json.dump(norm_config, cf, ensure_ascii=False, indent=2)

        except Exception as fe:

            logger.warning(f"Could not persist subtitle_config file on segment update: {fe}")



        # Sync edited text into translation_segments table in Postgres

        try:

            with db.conn.cursor() as cur:

                for s_idx, s in enumerate(segments):

                    txt = s.get("translated_text") or s.get("text", "")

                    cur.execute("""

                        UPDATE translation_segments ts

                        SET edited_text = %s, translated_text = %s, updated_at = NOW()

                        FROM transcript_segments tr

                        WHERE ts.transcript_segment_id = tr.id

                          AND tr.video_id = %s

                          AND ts.target_language = %s

                          AND tr.sequence = %s

                    """, (txt, txt, video_id, lang_clean, s_idx + 1))

                db.conn.commit()

        except Exception as dbe:

            logger.debug(f"DB sync translation_segments note: {dbe}")



        db.commit()

    except Exception as se:

        logger.warning(f"Could not re-generate all subtitle files on segments update: {se}")



    return {

        "video_id": video_id,

        "language": lang_clean,

        "segments": segments,

        "count": len(segments),

        "status": "updated",

        "config": norm_config,

        "subtitle_mask": snap.get("subtitle_mask"),

        "overlay_config": snap.get("overlay_config"),

        "message": f"Successfully updated {len(segments)} subtitle segments and synchronized files"

    }





@router.get("/{video_id}/subtitles")

async def list_subtitles(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """List generated subtitle files."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    subtitle_dir = os.path.dirname(video.subtitle_path) if video.subtitle_path else None

    

    subtitles = []

    if subtitle_dir and os.path.exists(subtitle_dir):

        for file in os.listdir(subtitle_dir):

            if file.startswith("subtitles_") and file.endswith((".srt", ".vtt", ".ass")):

                lang = file.replace("subtitles_", "").split(".")[0]

                subtitles.append({

                    "language": lang,

                    "format": file.split(".")[-1],

                    "path": os.path.join(subtitle_dir, file),

                    "size": os.path.getsize(os.path.join(subtitle_dir, file))

                })

    

    return {

        "video_id": video_id,

        "subtitles": subtitles,

        "count": len(subtitles)

    }





@router.get("/{video_id}/subtitles/{language}")

async def get_subtitles(

    video_id: int,

    language: str,

    format: Optional[str] = Query(None, description="Subtitle format: srt, vtt, ass"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get subtitles for a language with optional format selection."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    subtitle_dir = os.path.dirname(video.subtitle_path) if video.subtitle_path and os.path.exists(video.subtitle_path) else None

    if not subtitle_dir:

        alt_dir = OUTPUT_DIR / f"transcript_{video_id}"

        if alt_dir.exists():

            subtitle_dir = str(alt_dir)



    if subtitle_dir:

        req_fmt = (format or "srt").lower().lstrip(".")

        target_path = os.path.join(subtitle_dir, f"subtitles_{language}.{req_fmt}")

        

        # If requested format does not exist, try auto-generating from .srt

        if not os.path.exists(target_path):

            srt_path = os.path.join(subtitle_dir, f"subtitles_{language}.srt")

            if os.path.exists(srt_path):

                with open(srt_path, 'r', encoding='utf-8') as f:

                    srt_data = f.read()

                if req_fmt == "vtt":

                    vtt_content = SubtitleService.srt_to_vtt(srt_data)

                    with open(target_path, 'w', encoding='utf-8') as f:

                        f.write(vtt_content)

                elif req_fmt == "ass":

                    # Generate ASS from SRT

                    pass

        

        if os.path.exists(target_path):

            with open(target_path, 'r', encoding='utf-8') as f:

                content = f.read()

            return {

                "video_id": video_id,

                "language": language,

                "format": req_fmt,

                "content": content

            }

        

        # Fallback to any existing subtitle format

        for ext in ['.srt', '.vtt', '.ass']:

            fallback_path = os.path.join(subtitle_dir, f"subtitles_{language}{ext}")

            if os.path.exists(fallback_path):

                with open(fallback_path, 'r', encoding='utf-8') as f:

                    content = f.read()

                return {

                    "video_id": video_id,

                    "language": language,

                    "format": ext[1:],

                    "content": content

                }

    

    raise HTTPException(404, f"Subtitles for language '{language}' not found")





@router.get("/{video_id}/subtitles/{language}/download")

async def download_subtitles_file(

    video_id: int,

    language: str,

    format: str = Query("srt", regex="^(srt|vtt|ass)$"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Download subtitle file."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    subtitle_dir = os.path.dirname(video.subtitle_path) if video.subtitle_path and os.path.exists(video.subtitle_path) else None

    if not subtitle_dir:

        alt_dir = OUTPUT_DIR / f"transcript_{video_id}"

        if alt_dir.exists():

            subtitle_dir = str(alt_dir)

    

    if subtitle_dir:

        subtitle_path = os.path.join(subtitle_dir, f"subtitles_{language}.{format}")

        # If missing, auto-convert from SRT if format is VTT

        if not os.path.exists(subtitle_path) and format == "vtt":

            srt_path = os.path.join(subtitle_dir, f"subtitles_{language}.srt")

            if os.path.exists(srt_path):

                with open(srt_path, 'r', encoding='utf-8') as f:

                    srt_data = f.read()

                vtt_data = SubtitleService.srt_to_vtt(srt_data)

                with open(subtitle_path, 'w', encoding='utf-8') as f:

                    f.write(vtt_data)

        

        if os.path.exists(subtitle_path):

            media_type = "text/plain; charset=utf-8" if format in ["srt", "ass"] else "text/vtt; charset=utf-8"

            return FileResponse(

                subtitle_path,

                media_type=media_type,

                filename=f"subtitles_{language}.{format}"

            )

    

    raise HTTPException(404, f"Subtitles for language '{language}' not found")





@router.get("/{video_id}/subtitles/download")

async def download_default_subtitles_file(

    video_id: int,

    language: Optional[str] = Query(None, description="Optional subtitle language code (e.g. vi, en)"),

    format: str = Query("srt", regex="^(srt|vtt|ass)$"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Download subtitle file for a video, resolving language from video record or available files."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    target_lang = language or video.target_language or "vi"

    subtitle_dir = os.path.dirname(video.subtitle_path) if video.subtitle_path and os.path.exists(video.subtitle_path) else None

    if not subtitle_dir:

        alt_dir = OUTPUT_DIR / f"transcript_{video_id}"

        if alt_dir.exists():

            subtitle_dir = str(alt_dir)

            

    if subtitle_dir:

        # Check requested target_lang first

        subtitle_path = os.path.join(subtitle_dir, f"subtitles_{target_lang}.{format}")

        if not os.path.exists(subtitle_path) and os.path.exists(os.path.join(subtitle_dir, f"subtitles_{target_lang}.srt")) and format == "vtt":

            srt_path = os.path.join(subtitle_dir, f"subtitles_{target_lang}.srt")

            with open(srt_path, "r", encoding="utf-8") as f:

                srt_data = f.read()

            vtt_data = SubtitleService.srt_to_vtt(srt_data)

            subtitle_path = os.path.join(subtitle_dir, f"subtitles_{target_lang}.vtt")

            with open(subtitle_path, "w", encoding="utf-8") as f:

                f.write(vtt_data)



        # Check default subtitles.srt

        if not os.path.exists(subtitle_path):

            def_path = os.path.join(subtitle_dir, f"subtitles.{format}")

            if os.path.exists(def_path):

                subtitle_path = def_path



        # Check any matching subtitle file

        if not os.path.exists(subtitle_path):

            for candidate in Path(subtitle_dir).glob(f"*.{format}"):

                subtitle_path = str(candidate)

                break



        if os.path.exists(subtitle_path):

            media_type = "text/plain; charset=utf-8" if format in ["srt", "ass"] else "text/vtt; charset=utf-8"

            safe_title = (video.title or f"video_{video_id}").replace('"', "").strip()

            return FileResponse(

                subtitle_path,

                media_type=media_type,

                filename=f"Subtitles_{safe_title}.{format}",

                headers={"Content-Disposition": f'attachment; filename="Subtitles_{video_id}.{format}"'}

            )



    raise HTTPException(404, f"Subtitles not found for video #{video_id}")





# ============================================================

# TTS / VOICE

# ============================================================



@router.get("/{video_id}/voices")

async def list_voices(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """List detected/available speaker voices."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    speakers = db.query(SpeakerProfile).filter(SpeakerProfile.video_id == video_id).all()

    

    from app.core.config import get_elevenlabs_voices

    eleven_map = get_elevenlabs_voices()



    return {

        "video_id": video_id,

        "speakers": [

            {

                "id": s.id,

                "label": s.speaker_label,

                "language": s.language,

                "gender": s.gender,

                "voice_sample_path": s.voice_sample_path

            }

            for s in speakers

        ],

        "elevenlabs_voices": [

            {"name": name, "id": vid}

            for name, vid in eleven_map.items()

        ],

        "count": len(speakers)

    }





@router.get("/{video_id}/speakers/{speaker_id}/sample")

@router.get("/{video_id}/vocal/sample")

async def get_speaker_sample(

    video_id: int,

    speaker_id: Optional[int] = None,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Serve the original voice sample used for speaker cloning."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")



    speaker = None

    if speaker_id is not None:

        speaker = db.query(SpeakerProfile).filter(

            SpeakerProfile.video_id == video_id,

            SpeakerProfile.id == speaker_id

        ).first()

    

    # Fallback to first speaker for this video if speaker_id not found or not provided

    if not speaker:

        speaker = db.query(SpeakerProfile).filter(

            SpeakerProfile.video_id == video_id

        ).order_by(SpeakerProfile.id.asc()).first()



    # 1. If speaker already has an existing valid voice sample file

    if speaker and speaker.voice_sample_path and os.path.exists(speaker.voice_sample_path):

        return FileResponse(

            speaker.voice_sample_path,

            media_type="audio/wav",

            filename=f"speaker_{speaker.id}_sample.wav",

            headers={"Content-Disposition": f"inline; filename=speaker_{speaker.id}_sample.wav"}

        )



    # 2. Find source audio to extract sample from

    source_audio = None

    candidates = [

        video.extracted_vocal_path,

        str(OUTPUT_DIR / f"audio_{video_id}" / "audio.wav"),

        str(OUTPUT_DIR / f"audio_{video_id}" / "vocals.wav"),

    ]

    # Check htdemucs recursive files if vocals were separated

    audio_dir = OUTPUT_DIR / f"audio_{video_id}"

    if audio_dir.exists():

        for root, _, files in os.walk(audio_dir):

            for f in files:

                if f in ("vocals.wav", "audio.wav"):

                    p = os.path.join(root, f)

                    if p not in candidates:

                        candidates.append(p)



    for c in candidates:

        if c and os.path.exists(c):

            source_audio = c

            break



    # If no separated audio exists yet, check raw uploaded video file

    if not source_audio:

        for file in UPLOAD_DIR.glob(f"{video_id}_*"):

            if file.is_file():

                source_audio = str(file)

                break



    if not source_audio or not os.path.exists(source_audio):

        raise HTTPException(404, "Vocal sample not found")



    # 3. Determine start and duration for sample from speaker transcript segments

    start_time = 0.0

    duration = 8.0



    if speaker:

        seg = db.query(TranscriptSegment).filter(

            TranscriptSegment.video_id == video_id,

            TranscriptSegment.speaker_id == speaker.id

        ).order_by(TranscriptSegment.sequence.asc()).first()

        if seg and seg.start_time is not None and seg.end_time is not None:

            start_time = float(seg.start_time)

            seg_dur = float(seg.end_time) - start_time

            if seg_dur >= 3.0:

                duration = min(seg_dur, 8.0)



    # 4. Extract an 8-second 24kHz mono audio sample slice using ffmpeg

    sample_dir = OUTPUT_DIR / f"audio_{video_id}"

    sample_dir.mkdir(parents=True, exist_ok=True)

    sample_filename = f"speaker_{speaker.id if speaker else (speaker_id or 1)}_sample.wav"

    sample_path = sample_dir / sample_filename



    try:

        import subprocess

        cmd = [

            "ffmpeg", "-y",

            "-ss", str(start_time),

            "-t", str(duration),

            "-i", source_audio,

            "-vn",

            "-ac", "1",

            "-ar", "24000",

            "-c:a", "pcm_s16le",

            str(sample_path)

        ]

        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)



        if speaker and os.path.exists(sample_path):

            speaker.voice_sample_path = str(sample_path)

            db.commit()



        return FileResponse(

            str(sample_path),

            media_type="audio/wav",

            filename=sample_filename,

            headers={"Content-Disposition": f"inline; filename={sample_filename}"}

        )

    except Exception as e:

        logger.warning(f"FFmpeg slicing failed, serving source audio directly: {e}")

        return FileResponse(

            source_audio,

            media_type="audio/wav",

            filename=sample_filename,

            headers={"Content-Disposition": f"inline; filename={sample_filename}"}

        )





@router.get("/{video_id}/audio/vocal")

async def get_vocal_track_stream(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Serve the isolated original vocal track for real-time mixer playback."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    candidates = [

        video.extracted_vocal_path,

        str(OUTPUT_DIR / f"audio_{video_id}" / "vocals.wav"),

        str(OUTPUT_DIR / f"audio_{video_id}" / "audio.wav"),

    ]

    audio_dir = OUTPUT_DIR / f"audio_{video_id}"

    if audio_dir.exists():

        for root, _, files in os.walk(audio_dir):

            for f in files:

                if f in ("vocals.wav", "audio.wav"):

                    p = os.path.join(root, f)

                    if p not in candidates:

                        candidates.append(p)

    for c in candidates:

        if c and os.path.exists(c) and os.path.getsize(c) > 1024:

            return FileResponse(

                c,

                media_type="audio/wav",

                filename=f"video_{video_id}_vocal.wav",

                headers={"Content-Disposition": f"inline; filename=video_{video_id}_vocal.wav"}

            )

    raise HTTPException(404, "Original vocal track not available")





@router.get("/{video_id}/audio/bgm")

async def get_bgm_track_stream(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Serve the isolated background music (BGM/no_vocals) track for real-time mixer playback."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    candidates = [

        video.background_music_path,

    ]

    audio_dir = OUTPUT_DIR / f"audio_{video_id}"

    if audio_dir.exists():

        for root, _, files in os.walk(audio_dir):

            for f in files:

                f_lower = f.lower()

                if "no_vocals" in f_lower or "bgm" in f_lower or "instrumental" in f_lower:

                    p = os.path.join(root, f)

                    if p not in candidates:

                        candidates.append(p)

    for c in candidates:

        if c and os.path.exists(c) and os.path.getsize(c) > 1024:

            return FileResponse(

                c,

                media_type="audio/wav",

                filename=f"video_{video_id}_bgm.wav",

                headers={"Content-Disposition": f"inline; filename=video_{video_id}_bgm.wav"}

            )

    raise HTTPException(404, "Original BGM track not available")





@router.post("/{video_id}/tts")

async def generate_tts(

    video_id: int,

    response: Response,

    language: str = Query(..., description="Target language for TTS"),

    speaker_id: Optional[int] = Query(None, description="Speaker ID for voice cloning"),

    voice_id: Optional[str] = Query(None, description="ElevenLabs or specific voice ID"),

    model: Optional[str] = Query(None, description="TTS engine/model override (e.g., elevenlabs)"),

    style: str = Query("neutral", description="Speaking style"),

    speed: float = Query(1.0, description="Speaking speed multiplier (0.5 - 2.0)"),

    sync: bool = Query(False, description="Run synchronously instead of dispatching to Celery worker"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Generate speech from translated text with voice selection and style (supports HTTP 202 Async & Sync)."""

    logger.info(f" Starting TTS generation for video {video_id}")

    logger.info(f"   Language: {language}, Style: {style}, Speed: {speed}, Model: {model}, Voice: {voice_id}")

    

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    # Enforce AI credit deduction for Neural TTS from ai_models table

    config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

    if model and config:

        config.tts_model = model

        db.commit()

    tts_model = model or (config.tts_model if config and config.tts_model else "xtts_v2")

    validate_model_access(user_id, tts_model)

    

    # Coqui XTTS-v2 language constraint check

    xtts_supported = {"en", "es", "fr", "de", "it", "pt", "pl", "tr", "ru", "nl", "cs", "ar", "zh", "zh-cn", "ja", "hu", "ko", "hi"}

    clean_lang = (language or "").lower().strip()

    if ("xtts" in tts_model.lower() or "coqui" in tts_model.lower()) and clean_lang not in xtts_supported:

        raise HTTPException(

            status.HTTP_400_BAD_REQUEST,

            f"Mô hình Coqui XTTS-v2 không hỗ trợ ngôn ngữ '{language.upper()}'. Vui lòng chọn Microsoft Edge-TTS hoặc ElevenLabs."

        )



    # Check word quota before proceeding

    quota = get_user_effective_quota(user_id)

    rem_words = quota.get("words", {}).get("remaining_words", 0)

    if rem_words <= 0:

        raise HTTPException(

            status.HTTP_402_PAYMENT_REQUIRED,

            f"Không đủ hạn mức từ (word quota) để tạo giọng nói AI (còn lại: {rem_words} từ). Vui lòng nâng cấp gói."

        )

    

    # Find translation

    translation_dir = os.path.dirname(video.transcript_path) if video.transcript_path else None

    if not translation_dir:

        logger.error(f" Transcript directory not found for video {video_id}")

        raise HTTPException(404, "Transcript directory not found")

    

    translation_path = os.path.join(translation_dir, f"translation_{language}.json")

    if not os.path.exists(translation_path):

        logger.error(f" Translation not found for video {video_id}, language {language}")

        raise HTTPException(404, f"Translation for {language} not found")

    

    # Load translation data

    try:

        with open(translation_path, 'r', encoding='utf-8') as f:

            data = json.load(f)

            segments = data.get("segments", [])

        logger.info(f" Loaded {len(segments)} segments from translation")



        # Enforce word quota deduction for tokenize-based subscription

        raw_words = TokenizerService.count_segments_words(segments)

        if raw_words <= 0:

            raw_words = TokenizerService.estimate_video_words(video.duration or 60.0)

        multiplier = get_model_word_multiplier(tts_model, default_multiplier=1)

        tts_words = raw_words * multiplier

        deduct_user_words(

            user_id=user_id,

            words_amount=tts_words,

            service_type="TTS_SYNTHESIS",

            description=f"Voice TTS ({tts_model}, {language}, {multiplier}x) for video #{video_id} ({tts_words} words)",

            video_id=video_id,

        )

    except Exception as e:

        logger.error(f" Failed to read translation: {e}")

        raise HTTPException(500, f"Failed to read translation: {str(e)}")

    

    if not segments:

        logger.error(f" No segments found in translation for video {video_id}")

        raise HTTPException(400, "No segments found in translation")



    # ============================================================

    # ASYNCHRONOUS CELERY DISPATCH (Default Mode: HTTP 202 Accepted)

    # ============================================================

    if not sync:

        from app.services.job_service import JobService

        from app.core.config import REDIS_URL

        import redis



        lock_key = f"lock:video:{video_id}:step:tts"

        r = None

        try:

            r = redis.Redis.from_url(REDIS_URL)

            acquired = r.set(lock_key, "active", nx=True, ex=3600)

            if not acquired:

                refund_user_credits(

                    user_id=user_id,

                    credits_amount=credits_needed,

                    reason=f"Duplicate TTS synthesis request for video #{video_id}",

                    video_id=video_id,

                )

                refund_user_words(

                    user_id=user_id,

                    words_amount=tts_words,

                    reason=f"Duplicate TTS synthesis request for video #{video_id}",

                    video_id=video_id,

                )

                raise HTTPException(

                    status.HTTP_409_CONFLICT,

                    "Voice synthesis task is already in progress for this video."

                )

        except HTTPException:

            raise

        except Exception as re_err:

            logger.warning(f"Could not check Redis lock: {re_err}")



        try:

            job_service = JobService(db)

            job = job_service.create_job(

                video_id=video_id,

                triggered_by=user_id,

                config={

                    "language": language,

                    "speaker_id": speaker_id,

                    "voice_id": voice_id,

                    "style": style,

                    "speed": speed,

                    "words_needed": tts_words,

                    "mode": "single_step",

                    "step": "tts"

                },

                step="tts"

            )



            task = task_generate_tts_step.delay(

                video_id, user_id, language, speaker_id, style, speed, str(job.id), voice_id, tts_model

            )

            job_cfg = job.config_json or {}

            if isinstance(job_cfg, str):

                try:

                    job_cfg = json.loads(job_cfg)

                except Exception:

                    job_cfg = {}

            job_cfg["celery_task_id"] = task.id

            job.config_json = job_cfg

            db.commit()



            response.status_code = status.HTTP_202_ACCEPTED

            return {

                "video_id": video_id,

                "job_id": str(job.id),

                "celery_task_id": task.id,

                "step": "tts",

                "language": language,

                "status": "processing",

                "message": "Voice synthesis task dispatched to background worker"

            }

        except Exception as te:

            logger.error(f"Failed to dispatch Celery TTS task for video {video_id}: {te}")

            if r:

                try:

                    r.delete(lock_key)

                except Exception:

                    pass

            refund_user_words(

                user_id=user_id,

                words_amount=tts_words,

                reason=f"Failed to dispatch TTS task for video #{video_id}",

                video_id=video_id,

            )

            raise HTTPException(500, f"Failed to start async voice synthesis: {te}")



    # Get vocal path for voice cloning

    vocal_path = video.extracted_vocal_path

    if not vocal_path or not os.path.exists(vocal_path):

        logger.warning(f" No vocal track found for video {video_id}, using default voice")

        vocal_path = None

    else:

        logger.info(f" Using vocal track for voice cloning: {vocal_path}")

    

    # Language mapping for XTTS

    from app.core.languages import TARGET_LANGUAGE_MAP

    lang_config = TARGET_LANGUAGE_MAP.get(language)

    xtts_lang = lang_config["xtts"] if lang_config else "en"

    logger.info(f" XTTS language: {xtts_lang}")

    

    tts_service = TTSAlignerService()

    

    # Create TTS directory

    tts_dir = OUTPUT_DIR / f"tts_{video_id}"

    tts_dir.mkdir(parents=True, exist_ok=True)

    tts_path = tts_dir / f"tts_{language}.wav"

    

    try:

        # Generate TTS

        logger.info(f" Generating TTS for {len(segments)} segments...")

        voice_id_str = voice_id or (str(speaker_id) if speaker_id is not None else None)

        tts_service.generate_tts_with_alignment(

            segments=segments,

            output_path=str(tts_path),

            temp_dir=str(tts_dir),

            vocal_path=vocal_path,

            tgt_lang=xtts_lang,

            video_id=video_id,

            voice_id=voice_id_str,

            model=tts_model

        )

        

        # Validate the generated file

        if not os.path.exists(tts_path):

            logger.error(f" TTS file was not created: {tts_path}")

            raise HTTPException(500, "TTS file was not created")

        

        file_size = os.path.getsize(tts_path)

        if file_size < 1024:

            logger.error(f" TTS file is too small: {file_size} bytes")

            raise HTTPException(400, f"TTS audio file is corrupted or empty ({file_size} bytes)")

        

        logger.info(f" TTS generated successfully: {tts_path} ({file_size} bytes)")

        

        # Apply speed adjustment if needed

        if speed != 1.0:

            logger.info(f" Adjusting speed to {speed}x")

            temp_path = tts_dir / f"tts_{language}_temp.wav"

            try:

                subprocess.run([

                    "ffmpeg", "-y", "-i", str(tts_path),

                    "-filter:a", f"atempo={speed}",

                    str(temp_path)

                ], check=True, capture_output=True)

                

                # Replace with speed-adjusted version

                shutil.move(str(temp_path), str(tts_path))

                

                # Validate again

                if os.path.getsize(tts_path) < 1024:

                    logger.error(f" Speed-adjusted TTS file is corrupted")

                    raise HTTPException(400, "Speed-adjusted TTS file is corrupted")

                    

            except subprocess.CalledProcessError as e:

                logger.error(f" Speed adjustment failed: {e.stderr}")

                # Continue with original file

        

        # Update video record

        video.dubbed_audio_path = str(tts_path)

        video.current_step = "dubbing"

        video.progress = max(int(video.progress or 0), 85)

        db.commit()

        

        logger.info(f" TTS generation completed for video {video_id}")

        

        return {

            "video_id": video_id,

            "language": language,

            "style": style,

            "speed": speed,

            "tts_path": str(tts_path),

            "file_size": file_size,

            "status": "completed",

            "message": "TTS generated successfully"

        }

        

    except HTTPException:

        raise

    except Exception as e:

        logger.error(f" TTS generation failed: {str(e)}")

        import traceback

        logger.error(traceback.format_exc())

        raise HTTPException(500, f"TTS generation failed: {str(e)}")

    

    

@router.get("/{video_id}/tts/{language}")

async def get_tts(

    video_id: int,

    language: str,

    request: Request,

    preview: bool = Query(False, description="Get preview audio"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get generated TTS information or preview audio."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    tts_dir = OUTPUT_DIR / f"tts_{video_id}"

    lang_clean = (language or "vi").lower().split("-")[0].split("_")[0]

    tts_path = tts_dir / f"tts_{language}.wav"

    if not tts_path.exists():

        tts_path = tts_dir / f"tts_{lang_clean}.wav"

    if not tts_path.exists() and video.dubbed_audio_path and os.path.exists(video.dubbed_audio_path):

        tts_path = Path(video.dubbed_audio_path)

    if not tts_path.exists():

        resolved_tts = resolve_tts_audio_path(video_id, language, video.dubbed_audio_path)

        if resolved_tts:

            tts_path = Path(resolved_tts)

    

    if tts_path.exists():

        file_size = os.path.getsize(tts_path)

        

        # Check if file is valid

        if file_size < 1024:

            logger.warning(f" TTS file {tts_path} is too small ({file_size} bytes)")

            return {

                "video_id": video_id,

                "language": language,

                "status": "corrupted",

                "message": f"TTS file is corrupted ({file_size} bytes)",

                "tts_path": str(tts_path),

                "size": file_size

            }

        

        if preview:

            # Verify it's a valid audio file

            try:

                # Quick validation with ffprobe

                probe_cmd = [

                    "ffprobe",

                    "-v", "error",

                    "-show_entries", "format=duration",

                    "-of", "default=noprint_wrappers=1:nokey=1",

                    str(tts_path)

                ]

                result = subprocess.run(probe_cmd, capture_output=True, text=True)

                if result.returncode != 0:

                    logger.error(f" Invalid audio file: {result.stderr}")

                    raise HTTPException(400, "TTS file is corrupted")

                

                duration = float(result.stdout.strip()) if result.stdout else 0

                if duration < 0.1:

                    logger.warning(f" TTS file has very short duration: {duration}s")

            except Exception as e:

                logger.error(f" Error validating TTS file: {e}")

                # Still try to serve it

                pass

            

            safe_ascii = tts_path.name.encode("ascii", "ignore").decode("ascii").strip()
            if not safe_ascii or safe_ascii.startswith("."):
                safe_ascii = f"tts_{language}_preview.wav"
            encoded_name = urllib.parse.quote(tts_path.name)
            content_disp = f'inline; filename="{safe_ascii}"; filename*=UTF-8\'\'{encoded_name}'

            return create_range_streaming_response(
                file_path=tts_path,
                request=request,
                media_type="audio/wav",
                content_disp=content_disp
            )

        

        calculated_duration = 0.0

        try:

            probe_cmd = [

                "ffprobe", "-v", "error",

                "-show_entries", "format=duration",

                "-of", "default=noprint_wrappers=1:nokey=1",

                str(tts_path)

            ]

            probe_res = subprocess.run(probe_cmd, capture_output=True, text=True, timeout=5)

            if probe_res.returncode == 0 and probe_res.stdout:

                calculated_duration = round(float(probe_res.stdout.strip()), 2)

        except Exception:

            pass



        return {

            "video_id": video_id,

            "language": language,

            "tts_path": str(tts_path),

            "size": file_size,

            "duration": calculated_duration,

            "status": "available"

        }

    

    if preview:

        raise HTTPException(

            status_code=status.HTTP_404_NOT_FOUND,

            detail="TTS audio preview not available yet. Please generate TTS first."

        )

    return {

        "video_id": video_id,

        "language": language,

        "status": "not_generated",

        "message": "TTS not generated yet. Use POST /tts first"

    }





@router.post("/{video_id}/tts/segment/{segment_id}")

@router.post("/{video_id}/tts/segments/{segment_id}/resynthesize")

async def resynthesize_segment(

    video_id: int,

    segment_id: int,

    payload: Dict[str, Any] = Body(...),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Micro-resynthesize a single TTS segment chunk in real time (< 1s)."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    new_text = payload.get("text", "").strip()

    if not new_text:

        raise HTTPException(400, "Text cannot be empty for resynthesis")

    

    tgt_lang = payload.get("language") or "vi"

    speed = float(payload.get("speed", 1.0))

    voice_id = payload.get("voice_id")

    model = payload.get("model")

    

    # Locate vocal track if available

    vocal_path = video.extracted_vocal_path

    if not vocal_path or not os.path.exists(vocal_path):

        canonical_audio = OUTPUT_DIR / f"audio_{video_id}" / "audio.wav"

        if canonical_audio.exists():

            vocal_path = str(canonical_audio)



    # Load segments metadata for duration calibration

    segments_meta = None

    translation_dir = os.path.dirname(video.transcript_path) if video.transcript_path else None

    if translation_dir:

        t_path = os.path.join(translation_dir, f"translation_{tgt_lang}.json")

        if os.path.exists(t_path):

            try:

                with open(t_path, "r", encoding="utf-8") as f:

                    t_data = json.load(f)

                    segments_meta = t_data.get("segments", [])

            except Exception:

                pass



    master_path = video.dubbed_audio_path or str(OUTPUT_DIR / f"tts_{video_id}" / f"tts_{tgt_lang}.wav")



    from app.services.tts_aligner_service import TTSAlignerService

    tts_service = TTSAlignerService()



    try:

        res = tts_service.resynthesize_single_segment(

            video_id=video_id,

            segment_id=segment_id,

            new_text=new_text,

            tgt_lang=tgt_lang,

            vocal_path=vocal_path,

            speed=speed,

            voice_id=voice_id,

            model=model,

            master_output_path=master_path,

            segments_meta=segments_meta,

        )

        return res

    except Exception as e:

        logger.error(f"Error resynthesizing segment #{segment_id}: {e}")

        raise HTTPException(500, f"Micro-TTS failed: {str(e)}")





@router.get("/{video_id}/tts/segments/{segment_id}/audio")

async def get_segment_audio(

    video_id: int,

    segment_id: int,

    language: str = Query("vi"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Serve single TTS audio chunk."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    chunk_file = OUTPUT_DIR / f"tts_{video_id}" / language / "chunks" / f"seg_{segment_id:04d}.wav"

    if not chunk_file.exists():

        chunk_file = OUTPUT_DIR / f"tts_{video_id}" / "chunks" / f"seg_{segment_id:04d}.wav"

    if not chunk_file.exists():

        chunk_file = OUTPUT_DIR / f"{video_id}" / "snippets" / f"seg_{segment_id}.wav"

        

    if not chunk_file.exists():

        raise HTTPException(404, f"Chunk audio for segment {segment_id} not found")

        

    return FileResponse(

        str(chunk_file),

        media_type="audio/wav",

        filename=f"chunk_{video_id}_{segment_id}.wav",

        headers={"Content-Disposition": f"inline; filename=chunk_{segment_id}.wav"}

    )







# ============================================================



RESOLUTION_TIER_RANK = {

    "360p": 1,

    "480p": 2,

    "720p": 3,

    "1080p": 4,

    "2k": 5,

    "1440p": 5,

    "4k": 6,

    "2160p": 6,

}



def validate_user_export_resolution(user_id: int, requested_quality: Optional[str]) -> None:

    """Validate that the requested export quality does not exceed user plan limit."""

    if not requested_quality:

        return

    quota = get_user_effective_quota(user_id)

    max_res = str(quota.get("limits", {}).get("max_export_resolution", "720p")).lower().strip()

    req_res = str(requested_quality).lower().strip()

    

    req_rank = RESOLUTION_TIER_RANK.get(req_res, 3)

    max_rank = RESOLUTION_TIER_RANK.get(max_res, 3)

    if req_rank > max_rank:

        plan_name = quota.get("plan_name", "Free")

        raise HTTPException(

            status_code=status.HTTP_403_FORBIDDEN,

            detail=f"Độ phân giải {requested_quality} vượt quá giới hạn xuất video của gói {plan_name} (Tối đa: {max_res.upper()}). Vui lòng nâng cấp gói Pro để xuất chất lượng cao hơn."

        )



# VIDEO DUBBING - UPDATED WITH HLS SUPPORT

# ============================================================



@router.post("/{video_id}/dub")

async def generate_dubbed_video(

    video_id: int,

    response: Response,

    language: str = Query(..., description="Target language for dubbing"),

    video_format: str = Query("mp4", description="Output video format: mp4, mov, avi"),

    quality: str = Query("1080p", description="Video quality: 360p, 720p, 1080p, 4K"),

    burn_subtitles: bool = Query(True, description="Burn subtitles into video (Hardsub)"),

    aspect_ratio: Optional[str] = Query(None, description="Aspect ratio crop/scale, e.g. 16:9, 9:16, 1:1, 4:3"),

    vocal_volume: Optional[float] = Query(None, description="Original vocal volume (0-150)%"),

    bgm_volume: Optional[float] = Query(None, description="Original BGM volume (0-150)%"),

    dub_volume: Optional[float] = Query(None, description="AI Dubbing volume (0-150)%"),

    sync: bool = Query(False, description="Run synchronously instead of dispatching to Celery worker"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Generate a complete dubbed video with format, quality, aspect ratio and 3-track audio mixer options (supports HTTP 202 Async & Sync)."""

    logger.info(f" Starting dubbing for video {video_id}")

    logger.info(f"   Language: {language}, Format: {video_format}, Quality: {quality}, BurnSubtitles: {burn_subtitles}, AspectRatio: {aspect_ratio}")

    

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    # Enforce resolution validation: if user plan max resolution is lower, automatically clamp quality for playback

    quota = get_user_effective_quota(user_id)

    max_res = str(quota.get("limits", {}).get("max_export_resolution", "720p")).lower().strip()

    req_rank = RESOLUTION_TIER_RANK.get(str(quality).lower().strip(), 3)

    max_rank = RESOLUTION_TIER_RANK.get(max_res, 3)

    if req_rank > max_rank:

        logger.info(f"[Dubbing] Quality {quality} exceeds plan limit ({max_res}). Automatically clamped to {max_res} for rendering.")

        quality = max_res



    # Enforce AI credit deduction for video dubbing render

    duration_mins = max(1, int(math.ceil((video.duration or 60) / 60.0)))

    # Check word quota before proceeding

    quota = get_user_effective_quota(user_id)

    rem_words = quota.get("words", {}).get("remaining_words", 0)

    dub_words = TokenizerService.estimate_video_words(video.duration or 60.0)

    if rem_words < dub_words:

        raise HTTPException(

            status.HTTP_402_PAYMENT_REQUIRED,

            f"Không đủ hạn mức từ (word quota) để xuất video lồng tiếng (~{dub_words} từ cần thiết, còn lại: {rem_words} từ). Vui lòng nâng cấp gói."

        )



    # Enforce word quota deduction for tokenize-based subscription

    dub_words = TokenizerService.estimate_video_words(video.duration or 60.0)

    deduct_user_words(

        user_id=user_id,

        words_amount=dub_words,

        service_type="DUBBING_RENDER",

        description=f"Dubbed video mixing ({language}) for video #{video_id} (~{dub_words} words)",

        video_id=video_id,

    )

    

    # Find original video file (with S3 auto-sync fallback)

    video_path = resolve_video_input_path(video, UPLOAD_DIR)

    if not video_path:

        for file in UPLOAD_DIR.glob(f"{video_id}_*"):

            video_path = str(file)

            break

    if not video_path:

        logger.error(f" Original video file not found for video {video_id}")

        raise HTTPException(404, "Original video not found")

    logger.info(f" Found original video: {video_path}")

    

    # Check TTS audio exists (with S3 auto-sync fallback)

    tts_path = resolve_tts_audio_path(video_id, language, video.dubbed_audio_path)

    if not tts_path or not os.path.exists(tts_path):

        logger.error(f" TTS not found for video {video_id}: {video.dubbed_audio_path}")

        raise HTTPException(400, "TTS not found. Generate TTS first.")

    

    # Check TTS file size

    tts_size = os.path.getsize(tts_path)

    if tts_size < 1024:

        logger.error(f" TTS file corrupted for video {video_id}: {tts_size} bytes")

        raise HTTPException(400, f"TTS audio file is corrupted or empty ({tts_size} bytes)")

    

    logger.info(f" TTS file found: {tts_path} ({tts_size} bytes)")



    # ============================================================

    # ASYNCHRONOUS CELERY DISPATCH (Default Mode: HTTP 202 Accepted)

    # ============================================================

    if not sync:

        from app.services.job_service import JobService

        from app.core.config import REDIS_URL

        import redis



        lock_key = f"lock:video:{video_id}:step:dub"

        r = None

        try:

            r = redis.Redis.from_url(REDIS_URL)

            acquired = r.set(lock_key, "active", nx=True, ex=3600)

            if not acquired:

                refund_user_credits(

                    user_id=user_id,

                    credits_amount=credits_needed,

                    reason=f"Duplicate dubbing request for video #{video_id}",

                    video_id=video_id,

                )

                refund_user_words(

                    user_id=user_id,

                    words_amount=dub_words,

                    reason=f"Duplicate dubbing request for video #{video_id}",

                    video_id=video_id,

                )

                raise HTTPException(

                    status.HTTP_409_CONFLICT,

                    "Video dubbing task is already in progress for this video."

                )

        except HTTPException:

            raise

        except Exception as re_err:

            logger.warning(f"Could not check Redis lock: {re_err}")



        try:

            job_service = JobService(db)

            job = job_service.create_job(

                video_id=video_id,

                triggered_by=user_id,

                config={

                    "language": language,

                    "video_format": video_format,

                    "quality": quality,

                    "burn_subtitles": burn_subtitles,

                    "aspect_ratio": aspect_ratio,

                    "vocal_volume": vocal_volume,

                    "bgm_volume": bgm_volume,

                    "dub_volume": dub_volume,

                    "words_needed": dub_words,

                    "mode": "single_step",

                    "step": "dub"

                },

                step="dub"

            )



            task = task_dub_mux_step.delay(

                video_id, user_id, language, video_format, quality, burn_subtitles, aspect_ratio, str(job.id),

                vocal_volume, bgm_volume, dub_volume

            )

            job_cfg = job.config_json or {}

            if isinstance(job_cfg, str):

                try:

                    job_cfg = json.loads(job_cfg)

                except Exception:

                    job_cfg = {}

            job_cfg["celery_task_id"] = task.id

            job.config_json = job_cfg

            db.commit()



            response.status_code = status.HTTP_202_ACCEPTED

            return {

                "video_id": video_id,

                "job_id": str(job.id),

                "celery_task_id": task.id,

                "step": "dub",

                "language": language,

                "quality": quality,

                "status": "processing",

                "message": "Video dubbing & muxing task dispatched to background worker"

            }

        except Exception as te:

            logger.error(f"Failed to dispatch Celery dubbing task for video {video_id}: {te}")

            if r:

                try:

                    r.delete(lock_key)

                except Exception:

                    pass

            refund_user_words(

                user_id=user_id,

                words_amount=dub_words,

                reason=f"Failed to dispatch dubbing task for video #{video_id}",

                video_id=video_id,

            )

            raise HTTPException(500, f"Failed to start async video dubbing: {te}")

    

    # ============================================================

    # ✅ FIXED: Handle BGM - Search multiple patterns and locations

    # ============================================================

    bgm_path = None

    

    # 1. Check if BGM path is saved in database

    if video.background_music_path and os.path.exists(video.background_music_path):

        bgm_path = video.background_music_path

        logger.info(f" Using BGM from video record: {bgm_path}")

    else:

        # 2. Search in audio directory with multiple patterns

        bgm_dir = OUTPUT_DIR / f"audio_{video_id}"

        if bgm_dir.exists():

            # Try different possible filenames

            possible_patterns = [

                "*bgm*.wav",

                "*no_vocals*.wav",      # ← Demucs output

                "*background*.wav",

                "*instrumental*.wav",

                "*.wav"                  # Last resort: any wav file

            ]

            

            bgm_files = []

            for pattern in possible_patterns:

                bgm_files = list(bgm_dir.glob(pattern))

                if bgm_files:

                    break

            

            # 3. Check in htdemucs subdirectory (Demucs output location)

            if not bgm_files:

                htdemucs_dir = bgm_dir / "htdemucs"

                if htdemucs_dir.exists():

                    for subdir in htdemucs_dir.iterdir():

                        if subdir.is_dir():

                            for pattern in possible_patterns:

                                bgm_files = list(subdir.glob(pattern))

                                if bgm_files:

                                    break

                            if bgm_files:

                                break

            

            # 4. Filter out vocal files (we want the non-vocal track)

            if bgm_files:

                # Prefer files with "no_vocals" or "bgm" in name

                bgm_files_filtered = []

                for f in bgm_files:

                    name_lower = f.name.lower()

                    if "no_vocals" in name_lower or "bgm" in name_lower or "background" in name_lower:

                        bgm_files_filtered.append(f)

                

                if bgm_files_filtered:

                    bgm_files = bgm_files_filtered

                

                bgm_path = str(bgm_files[0])

                logger.info(f" Found BGM at: {bgm_path}")

            else:

                logger.warning(f" No BGM found in: {bgm_dir}")

        else:

            logger.warning(f" Audio directory not found: {bgm_dir}")

    

    if not bgm_path:

        logger.warning(f" No BGM found for video {video_id}, using TTS only")

    # ============================================================

    

    audio_service = AudioService()

    

    # Create output filename

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    output_filename = f"dubbed_{language}_{quality}_{timestamp}_{uuid.uuid4().hex[:8]}.{video_format}"

    output_path = str(OUTPUT_DIR / output_filename)

    

    logger.info(f" Output path: {output_path}")

    

    try:

        import tempfile

        with tempfile.TemporaryDirectory() as temp_dir:

            logger.info(f" Starting audio mixing and muxing in temp dir: {temp_dir}")

            

            # Resolve subtitle path if subtitle burning is enabled (prioritize styled .ass)

            resolved_sub_path = None

            if burn_subtitles:

                cand_dir = OUTPUT_DIR / f"transcript_{video_id}"

                ass_file = cand_dir / f"subtitles_{language}.ass" if cand_dir.exists() else None

                if ass_file and ass_file.exists():

                    resolved_sub_path = str(ass_file)

                    video.subtitle_path = resolved_sub_path

                    db.commit()

                elif video.subtitle_path and os.path.exists(video.subtitle_path):

                    resolved_sub_path = video.subtitle_path

                elif cand_dir.exists():

                    for ext in [".ass", ".srt", ".vtt"]:

                        sub_candidate = cand_dir / f"subtitles_{language}{ext}"

                        if sub_candidate.exists():

                            resolved_sub_path = str(sub_candidate)

                            video.subtitle_path = resolved_sub_path

                            db.commit()

                            break



                if resolved_sub_path:

                    logger.info(f" Subtitles located for burning: {resolved_sub_path}")

                else:

                    logger.info(f"No subtitle file found for video {video_id}, proceeding without burning")



                # Re-generate .ass with saved subtitle config to ensure user styles are applied

                if resolved_sub_path and cand_dir.exists():

                    try:

                        from app.services.pipeline_steps import _load_subtitle_config

                        sub_cfg = _load_subtitle_config(video_id, language, video=video, db=db)

                        trans_file = cand_dir / f"translation_{language.lower().strip()}.json"

                        if trans_file.exists():

                            with open(trans_file, "r", encoding="utf-8") as tf:

                                trans_data = json.load(tf)

                                segments = trans_data.get("segments", [])

                            if segments:

                                sub_paths = SubtitleService.save_all_subtitles(

                                    segments=segments,

                                    base_dir=str(cand_dir),

                                    language=language.lower().strip(),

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



            # Auto-resolve aspect ratio, subtitle_mask, and overlay_config from snapshot_data or config if not provided

            final_aspect_ratio = aspect_ratio

            resolved_mask = None

            resolved_overlay = None



            snap = getattr(video, "snapshot_data", None) or {}

            if isinstance(snap, str):

                try:

                    snap = json.loads(snap)

                except Exception:

                    snap = {}



            sub_cfg = snap.get("subtitle_config", {})

            if not final_aspect_ratio:

                final_aspect_ratio = sub_cfg.get("aspect_ratio")



            resolved_mask = snap.get("subtitle_mask") or sub_cfg.get("subtitle_mask")

            resolved_overlay = snap.get("overlay_config") or sub_cfg.get("overlay_config")



            if not final_aspect_ratio or not resolved_mask:

                cand_dir = OUTPUT_DIR / f"transcript_{video_id}"

                cfg_file = cand_dir / f"subtitle_config_{language.lower().strip()}.json"

                if cfg_file.exists():

                    try:

                        with open(cfg_file, "r", encoding="utf-8") as f:

                            cfg_data = json.load(f)

                            if not final_aspect_ratio:

                                final_aspect_ratio = cfg_data.get("aspect_ratio")

                            if not resolved_mask:

                                resolved_mask = cfg_data.get("subtitle_mask")

                            if not resolved_overlay:

                                resolved_overlay = cfg_data.get("overlay_config")

                    except Exception:

                        pass



            logger.info(f" Applying aspect ratio for dubbing: {final_aspect_ratio or 'original/source'}")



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



            # Generate dubbed video and upload to S3 with HLS (non-blocking worker thread)

            result = await asyncio.to_thread(

                audio_service.mix_and_mux,

                video_path=video_path,

                tts_audio_path=tts_path,

                bgm_audio_path=bgm_path,

                final_output_path=output_path,

                temp_dir=temp_dir,

                video_id=video_id,

                language=language,

                quality=quality,

                generate_hls=True,  # ✅ Enable HLS generation

                subtitle_path=resolved_sub_path,

                burn_subtitles=burn_subtitles,

                aspect_ratio=final_aspect_ratio,

                subtitle_mask=resolved_mask,

                overlay_config=resolved_overlay,

                original_vocal_path=resolved_vocal_path,

                vocal_volume=raw_vocal_vol,

                bgm_volume=raw_bgm_vol,

                dub_volume=raw_dub_vol,

            )

        

        # Get results

        s3_key = result.get("s3_key")

        local_path = result.get("local_path")

        file_size = result.get("file_size", 0)

        hls_result = result.get("hls", {})

        error = result.get("error")

        

        logger.info(f" Dubbing completed for video {video_id}")

        logger.info(f"   Local path: {local_path}")

        logger.info(f"   File size: {file_size} bytes")

        

        if hls_result:

            logger.info(f"   HLS qualities: {hls_result.get('qualities', [])}")

            logger.info(f"   HLS segments: {hls_result.get('segment_count', 0)}")

            logger.info(f"   Master playlist: {hls_result.get('master_playlist_s3')}")

        

        if error:

            logger.warning(f" Warning: {error}")

        

        # Update video record

        if s3_key:

            video.output_path = s3_key

            video.status = VideoStatus.COMPLETED.value

            video.current_step = "completed"

            video.progress = 100

            video.resolution = quality

            video.file_size = file_size

            video.updated_at = datetime.utcnow()



            # Auto-extract updated thumbnail from translated output video

            try:

                if local_path and os.path.exists(local_path):

                    thumb_out_name = f"thumb_output_{video_id}.jpg"

                    thumb_local = Path(UPLOAD_DIR) / thumb_out_name

                    duration_val = float(getattr(video, "duration", 0) or 0)

                    ts = 1.0 if duration_val > 1.5 else 0.0

                    VideoService.extract_thumbnail(local_path, str(thumb_local), timestamp=ts)

                    thumb_s3_key = f"thumbnails/{video_id}/{thumb_out_name}"

                    storage_manager.upload_file(str(thumb_local), thumb_s3_key, content_type="image/jpeg")

                    video.thumbnail_path = thumb_s3_key

            except Exception as exc:

                logger.warning(f"Could not auto-extract thumbnail from output for video {video_id}: {exc}")



            # Clean up all previous renders in video_render_outputs for this video to avoid serving stale videos

            try:

                db.query(VideoRenderOutput).filter(

                    VideoRenderOutput.video_id == video_id,

                ).delete()

                

                master_vro = VideoRenderOutput(

                    video_id=video_id,

                    target_language=language.lower().strip(),

                    resolution=quality.lower().strip(),

                    format=video_format.lower().strip(),

                    dubbed_audio_path=video.dubbed_audio_path,

                    subtitle_path=video.subtitle_path,

                    output_video_path=s3_key,

                    file_size_bytes=file_size,

                    status="completed",

                )

                db.add(master_vro)

            except Exception as vro_err:

                logger.warning(f"Could not refresh video_render_outputs on dub: {vro_err}")



            db.commit()

            

            response = {

                "video_id": video_id,

                "language": language,

                "video_format": video_format,

                "quality": quality,

                "output_path": s3_key,

                "s3_path": s3_key,

                "s3_key": s3_key,

                "s3_uri": f"s3://{AWS_S3_BUCKET}/{s3_key}",

                "file_size": file_size,

                "status": "completed",

                "message": f"Dubbed video generated and uploaded to S3: {s3_key}",

                "has_burned_subtitles": bool(burn_subtitles and resolved_sub_path),

            }

            

            # ✅ Add HLS info if available

            if hls_result:

                response["hls"] = {

                    "master_playlist": hls_result.get("master_playlist_s3"),

                    "master_playlist_uri": f"s3://{AWS_S3_BUCKET}/{hls_result.get('master_playlist_s3')}",

                    "qualities": hls_result.get("qualities", []),

                    "segment_count": hls_result.get("segment_count", 0),

                    "s3_prefix": f"videos/{video_id}/hls/{language}"

                }

            

            if error:

                response["warning"] = error

            

            return response

        else:

            # Fallback to local path

            video.output_path = local_path

            video.status = VideoStatus.COMPLETED.value

            video.resolution = quality

            db.commit()

            

            return {

                "video_id": video_id,

                "language": language,

                "video_format": video_format,

                "quality": quality,

                "output_path": local_path,

                "file_size": file_size,

                "status": "completed",

                "message": f"Dubbed video generated locally: {local_path}"

            }

            

    except HTTPException:

        raise

    except Exception as e:

        logger.error(f" Dubbing failed for video {video_id}: {str(e)}")

        import traceback

        logger.error(traceback.format_exc())

        

        # Clean up failed output file

        if os.path.exists(output_path):

            try:

                os.remove(output_path)

                logger.info(f" Cleaned up failed output: {output_path}")

            except Exception as cleanup_error:

                logger.warning(f"Could not clean up {output_path}: {cleanup_error}")

        

        raise HTTPException(500, f"Dubbing failed: {str(e)}")

    

@router.get("/{video_id}/dub")

async def get_dubbing_status(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get dubbing status and generated output."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    # Check if video has S3 path

    if video.output_path and video.output_path.startswith("videos/"):

        return {

            "video_id": video_id,

            "status": "completed",

            "output_path": video.output_path,

            "s3_uri": f"s3://{AWS_S3_BUCKET}/{video.output_path}",

            "message": "Video is available on S3",

            "has_burned_subtitles": bool(video.subtitle_path),

        }

    

    # Check local file

    if video.output_path and os.path.exists(video.output_path):

        return {

            "video_id": video_id,

            "status": "completed",

            "output_path": video.output_path,

            "message": "Video is available locally",

            "has_burned_subtitles": bool(video.subtitle_path),

        }

    

    job = db.query(PipelineJob).filter(

        PipelineJob.video_id == video_id,

        PipelineJob.config_json.contains({"step": "dubbing"})

    ).order_by(PipelineJob.created_at.desc()).first()

    

    if not job:

        return {

            "video_id": video_id,

            "status": "not_started",

            "message": "No dubbing job found"

        }

    

    return {

        "video_id": video_id,

        "job_id": str(job.id),

        "status": job.status,

        "progress": job.progress,

        "error_message": job.error_message,

        "output_path": video.output_path if video.output_path else None

    }





# ============================================================

# DUBBED VIDEO RESOLUTION & TRANSCODING CACHE

# ============================================================



def resolve_or_transcode_video_quality(

    video: Video,

    language: str,

    quality: str,

    format: str,

    db: Session,

) -> str:

    """

    Resolves the S3 key (or local path) for a dubbed video at a specific quality/format.

    If it already exists in video_render_outputs or on S3, returns the key.

    Otherwise, transcodes from the best available source video, caches in S3,

    and records in video_render_outputs.

    """

    quality_clean = (quality or "1080p").lower().strip()

    format_clean = (format or "mp4").lower().strip()

    language_clean = (language or "vi").lower().strip()



    quality_heights = {

        "360p": 360,

        "720p": 720,

        "1080p": 1080,

        "2k": 1440,

        "4k": 2160,

    }

    target_height = quality_heights.get(quality_clean, 1080)



    # 1. First priority: Check if video.output_path is the master render matching this resolution & format

    if video.output_path:

        is_local_file = os.path.exists(video.output_path) and os.path.getsize(video.output_path) > 1024

        is_s3_file = video.output_path.startswith("videos/")

        matches_quality = (f"/{quality_clean}/" in video.output_path) or (f"_{quality_clean}_" in video.output_path) or (video.resolution and video.resolution.lower() == quality_clean) or quality_clean == "1080p"

        matches_format = video.output_path.endswith(f".{format_clean}") or (format_clean == "mp4" and video.output_path.endswith(".mp4"))

        

        if (is_local_file or is_s3_file) and matches_quality and matches_format:

            target_out = video.output_path

            # If it's a local file but S3 is preferred, check if already mirrored to S3

            if is_local_file and not is_s3_file:

                mirrored_s3_key = f"videos/{video.id}/dubbed_{language_clean}_{quality_clean}.{format_clean}"

                try:

                    storage_manager.upload_file(video.output_path, mirrored_s3_key, content_type="video/mp4")

                    target_out = mirrored_s3_key

                except Exception:

                    pass



            logger.info(f" video.output_path is the master render matching requested quality {quality_clean}: {target_out}")

            try:

                existing = db.query(VideoRenderOutput).filter(

                    VideoRenderOutput.video_id == video.id,

                    VideoRenderOutput.target_language == language_clean,

                    VideoRenderOutput.resolution == quality_clean,

                    VideoRenderOutput.format == format_clean,

                ).first()

                if existing:

                    existing.output_video_path = target_out

                    existing.status = "completed"

                    existing.file_size_bytes = video.file_size or (os.path.getsize(video.output_path) if is_local_file else 0)

                else:

                    vro = VideoRenderOutput(

                        video_id=video.id,

                        target_language=language_clean,

                        resolution=quality_clean,

                        format=format_clean,

                        dubbed_audio_path=video.dubbed_audio_path,

                        subtitle_path=video.subtitle_path,

                        output_video_path=target_out,

                        file_size_bytes=video.file_size or (os.path.getsize(video.output_path) if is_local_file else 0),

                        status="completed",

                    )

                    db.add(vro)

                db.commit()

            except Exception as db_err:

                db.rollback()

                logger.warning(f"Could not synchronize master output in video_render_outputs: {db_err}")

            return target_out



    # 2. Check video_render_outputs table for existing completed render

    try:

        cached_render = db.query(VideoRenderOutput).filter(

            VideoRenderOutput.video_id == video.id,

            VideoRenderOutput.target_language == language_clean,

            VideoRenderOutput.resolution == quality_clean,

            VideoRenderOutput.format == format_clean,

            VideoRenderOutput.status == "completed",

        ).first()

        if cached_render and cached_render.output_video_path:

            logger.info(f" Found cached render in DB for video {video.id} ({quality_clean}, {format_clean}): {cached_render.output_video_path}")

            return cached_render.output_video_path

    except Exception as exc:

        logger.warning(f"Failed to query video_render_outputs: {exc}")



    # 3. Locate source video locally or download from S3 (STRICTLY for this video)

    source_video_path: Optional[str] = None

    temp_download_path: Optional[str] = None



    if video.output_path:

        candidate_name = Path(video.output_path).name

        local_candidate = OUTPUT_DIR / candidate_name

        if local_candidate.exists() and local_candidate.stat().st_size > 1024:

            source_video_path = str(local_candidate)

        elif os.path.exists(video.output_path) and os.path.getsize(video.output_path) > 1024:

            source_video_path = video.output_path



    if not source_video_path and video.output_path and video.output_path.startswith("videos/"):

        temp_dir = OUTPUT_DIR / "temp_transcode"

        temp_dir.mkdir(parents=True, exist_ok=True)

        temp_download_path = str(temp_dir / f"src_{video.id}_{Path(video.output_path).name}")

        try:

            logger.info(f"Downloading base video {video.output_path} from S3 to {temp_download_path}")

            if storage_manager.download_file(video.output_path, temp_download_path):

                if os.path.exists(temp_download_path) and os.path.getsize(temp_download_path) > 1024:

                    source_video_path = temp_download_path

        except Exception as s3_err:

            logger.error(f"Failed to download source video from S3: {s3_err}")



    if not source_video_path and video.original_path:

        if os.path.exists(video.original_path):

            source_video_path = video.original_path



    if not source_video_path or not os.path.exists(source_video_path):

        raise HTTPException(404, f"No source video available to render {quality_clean} {format_clean}")



    # 4. Transcode to target resolution and format using FFmpeg

    render_dir = OUTPUT_DIR / "renders" / str(video.id) / language_clean / quality_clean

    render_dir.mkdir(parents=True, exist_ok=True)

    out_filename = f"dubbed_{language_clean}_{quality_clean}_{uuid.uuid4().hex[:8]}.{format_clean}"

    local_render_path = render_dir / out_filename



    logger.info(f" Transcoding video {video.id} to {quality_clean} ({target_height}p) -> {local_render_path}")



    ffmpeg_cmd = [

        "ffmpeg", "-y",

        "-i", source_video_path,

        "-vf", f"scale=-2:{target_height}",

        "-c:v", "libx264",

        "-preset", "veryfast",

        "-crf", "22",

        "-c:a", "aac",

        "-b:a", "192k",

        "-movflags", "+faststart",

        str(local_render_path)

    ]



    proc = subprocess.run(ffmpeg_cmd, capture_output=True, text=True)

    if proc.returncode != 0 or not local_render_path.exists() or local_render_path.stat().st_size < 1024:

        logger.error(f"FFmpeg transcoding failed: {proc.stderr}")

        if os.path.exists(source_video_path):

            shutil.copy2(source_video_path, str(local_render_path))

        else:

            raise HTTPException(500, f"FFmpeg transcoding failed: {proc.stderr[:200]}")



    file_size = local_render_path.stat().st_size

    logger.info(f" Transcoded successfully: {local_render_path} ({file_size} bytes)")



    # 5. Upload to S3

    s3_key = f"videos/{video.id}/dubbed/{language_clean}/{quality_clean}/{out_filename}"

    content_type = "video/mp4"

    if format_clean == "mov":

        content_type = "video/quicktime"

    elif format_clean == "avi":

        content_type = "video/x-msvideo"



    try:

        storage_manager.upload_file(str(local_render_path), s3_key, content_type=content_type)

        logger.info(f" Uploaded transcoded video to S3: {s3_key}")

    except Exception as upload_err:

        logger.error(f"Failed to upload transcoded video to S3: {upload_err}")

        raise HTTPException(500, f"Failed to upload transcoded video to storage: {upload_err}")



    # 6. Record in video_render_outputs table with UPSERT

    try:

        existing_render = db.query(VideoRenderOutput).filter(

            VideoRenderOutput.video_id == video.id,

            VideoRenderOutput.target_language == language_clean,

            VideoRenderOutput.resolution == quality_clean,

            VideoRenderOutput.format == format_clean,

        ).first()



        if existing_render:

            existing_render.output_video_path = s3_key

            existing_render.file_size_bytes = file_size

            existing_render.status = "completed"

            existing_render.dubbed_audio_path = video.dubbed_audio_path

            existing_render.subtitle_path = video.subtitle_path

        else:

            render_record = VideoRenderOutput(

                video_id=video.id,

                target_language=language_clean,

                resolution=quality_clean,

                format=format_clean,

                dubbed_audio_path=video.dubbed_audio_path,

                subtitle_path=video.subtitle_path,

                output_video_path=s3_key,

                file_size_bytes=file_size,

                status="completed",

            )

            db.add(render_record)

        db.commit()

        logger.info(" Recorded render in video_render_outputs")

    except Exception as db_err:

        db.rollback()

        logger.warning(f"Failed to save record to video_render_outputs: {db_err}")



    # Clean up temp download if created

    if temp_download_path and os.path.exists(temp_download_path):

        try:

            os.remove(temp_download_path)

        except Exception:

            pass



    return s3_key





@router.get("/{video_id}/dub/{language}/download")

async def download_dubbed_video(

    video_id: int,

    language: str,

    format: str = Query("mp4", description="Download format: mp4, mov, avi"),

    quality: str = Query("1080p", description="Video quality: 360p, 720p, 1080p, 2k, 4k"),

    preview: bool = Query(False, description="Whether this is a preview request"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Download or preview the dubbed video at requested quality and format."""

    logger.info(f" Download request for video {video_id}, language {language}, quality {quality}, format {format}, preview={preview}")

    

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    # Enforce resolution validation: allow preview within system, block when downloading to local file if exceeding plan

    if not preview:

        validate_user_export_resolution(user_id, quality)



    s3_key_or_path = resolve_or_transcode_video_quality(

        video=video,

        language=language,

        quality=quality,

        format=format,

        db=db,

    )

    

    content_type = "video/mp4"

    if format == "mov":

        content_type = "video/quicktime"

    elif format == "avi":

        content_type = "video/x-msvideo"

    

    disposition = "inline" if preview else "attachment"

    filename = f"dubbed_{language}_{quality}.{format}"

    

    if s3_key_or_path.startswith("videos/"):

        presigned_url = generate_browser_presigned_url(

            params={

                "Bucket": AWS_S3_BUCKET,

                "Key": s3_key_or_path,

                "ResponseContentType": content_type,

                "ResponseContentDisposition": f"{disposition}; filename={filename}",

            },

            expires_in=3600,

        )

        if preview:

            return {

                "url": presigned_url,

                "video_id": video_id,

                "quality": quality,

                "content_type": content_type,

            }

        return {

            "url": presigned_url,

            "video_id": video_id,

            "language": language,

            "quality": quality,

            "format": format,

            "message": "Presigned URL generated successfully",

        }

        

    # Local file fallback

    if os.path.exists(s3_key_or_path):

        return FileResponse(s3_key_or_path, media_type=content_type, filename=filename)

        

    raise HTTPException(404, "Dubbed video file not found")



# ============================================================

# REVIEW & EXPORT

# ============================================================



@router.get("/{video_id}/export/options")

async def get_export_options(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get available export options for the video."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    export_service = ExportService()

    available_exports = export_service.get_available_exports(video)

    

    return {

        "video_id": video_id,

        "title": video.title,

        "status": video.status,

        "available_exports": available_exports

    }





def _sanitize_export_filename(name: Optional[str], default_name: str, format_ext: Optional[str] = None) -> str:

    if not name or not name.strip():

        return default_name

    sanitized = re.sub(r'[\\/*?:"<>|#%\s]+', '_', name.strip())

    sanitized = re.sub(r'_+', '_', sanitized).strip('._ ')

    if format_ext and sanitized.lower().endswith(f".{format_ext.lower()}"):

        sanitized = sanitized[:-len(format_ext)-1].rstrip('._ ')

    return sanitized or default_name





@router.get("/{video_id}/export")

async def export_video(

    video_id: int,

    export_type: str = Query(..., description="Export type: final_video, subtitles, audio, transcript, translation"),

    format: str = Query("mp4", description="Export format"),

    quality: Optional[str] = Query(None, description="Video quality for final video"),

    language: Optional[str] = Query(None, description="Language for subtitles/translation"),

    custom_filename: Optional[str] = Query(None, description="Custom base filename for the exported file"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Export video with specified options and optional custom filename."""

    logger.info(f" Export request: video={video_id}, type={export_type}, format={format}, quality={quality}, custom_name={custom_filename}")

    

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    export_service = ExportService()

    

    if export_type == "final_video":

        quality_to_use = quality or "720p"

        # Validate export resolution against user plan

        validate_user_export_resolution(user_id, quality_to_use)

        s3_key_or_path = resolve_or_transcode_video_quality(

            video=video,

            language=language or "vi",

            quality=quality_to_use,

            format=format,

            db=db,

        )

        content_type = "video/mp4"

        if format == "mov":

            content_type = "video/quicktime"

        elif format == "avi":

            content_type = "video/x-msvideo"

            

        default_name = f"export_{quality_to_use}"

        base_name = _sanitize_export_filename(custom_filename, default_name, format)

        filename = f"{base_name}.{format}"

        if s3_key_or_path.startswith("videos/"):

            try:

                presigned_url = generate_browser_presigned_url(

                    params={

                        'Bucket': AWS_S3_BUCKET,

                        'Key': s3_key_or_path,

                        'ResponseContentType': content_type,

                        'ResponseContentDisposition': f'attachment; filename={filename}'

                    },

                    expires_in=3600

                )

                logger.info(f" Generated presigned URL for export: {presigned_url[:100]}...")

                return {

                    "url": presigned_url,

                    "video_id": video_id,

                    "quality": quality_to_use,

                    "format": format,

                    "filename": filename,

                    "message": "Presigned URL generated successfully"

                }

            except ClientError as e:

                logger.error(f" S3 error: {e}")

                raise HTTPException(500, f"S3 error: {str(e)}")

            except Exception as e:

                logger.error(f" Unexpected error: {e}")

                raise HTTPException(500, f"Error generating download URL: {str(e)}")



        if os.path.exists(s3_key_or_path):

            return FileResponse(s3_key_or_path, media_type=content_type, filename=filename)



        raise HTTPException(404, "Final video not found")

    

    elif export_type == "subtitles":

        if not language:

            config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

            language = config.target_language if config else "vi"

        

        subtitle_dir = os.path.dirname(video.subtitle_path) if video.subtitle_path else None

        if subtitle_dir:

            subtitle_path = os.path.join(subtitle_dir, f"subtitles_{language}.{format}")

            if os.path.exists(subtitle_path):

                default_name = f"subtitles_{language}"

                base_name = _sanitize_export_filename(custom_filename, default_name, format)

                return FileResponse(

                    subtitle_path,

                    media_type="text/plain" if format in ["srt", "ass"] else "text/vtt",

                    filename=f"{base_name}.{format}"

                )

        raise HTTPException(404, f"Subtitles for language '{language}' not found")

    

    elif export_type == "audio":

        if not video.dubbed_audio_path or not os.path.exists(video.dubbed_audio_path):

            raise HTTPException(404, "Audio file not found")

        

        output_path = export_service.export_audio(

            audio_path=video.dubbed_audio_path,

            format=format

        )

        default_name = f"audio_{language or 'track'}"

        base_name = _sanitize_export_filename(custom_filename, default_name, format)

        return FileResponse(

            output_path,

            media_type="audio/mpeg" if format == "mp3" else "audio/wav",

            filename=f"{base_name}.{format}"

        )

    

    elif export_type == "transcript":

        if not video.transcript_path or not os.path.exists(video.transcript_path):

            raise HTTPException(404, "Transcript not found")

        

        output_path = export_service.export_transcript(

            transcript_path=video.transcript_path,

            format=format

        )

        media_type = "text/plain" if format == "txt" else "application/json"

        default_name = "transcript"

        base_name = _sanitize_export_filename(custom_filename, default_name, format)

        return FileResponse(

            output_path,

            media_type=media_type,

            filename=f"{base_name}.{format}"

        )

    

    elif export_type == "translation":

        if not language:

            config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

            language = config.target_language if config else "vi"

        

        if video.transcript_path:

            translation_dir = os.path.dirname(video.transcript_path)

            translation_path = os.path.join(translation_dir, f"translation_{language}.json")

            if os.path.exists(translation_path):

                output_path = export_service.export_translation(

                    translation_path=translation_path,

                    format=format

                )

                media_type = "text/plain" if format == "txt" else "application/json"

                default_name = f"translation_{language}"

                base_name = _sanitize_export_filename(custom_filename, default_name, format)

                return FileResponse(

                    output_path,

                    media_type=media_type,

                    filename=f"{base_name}.{format}"

                )

        

        raise HTTPException(404, f"Translation for language '{language}' not found")

    

    raise HTTPException(400, f"Invalid export type: {export_type}")





@router.get("/{video_id}/export-zip")

async def export_all_assets_zip(

    video_id: int,

    background_tasks: BackgroundTasks,

    include_video: bool = Query(True, description="Include rendered final video"),

    include_subtitles: bool = Query(True, description="Include subtitle files and translations"),

    include_audio: bool = Query(True, description="Include dubbed audio and vocal tracks"),

    include_original: bool = Query(False, description="Include original heavy raw video"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """

    Step 6 (Review & Export): Bundle selected assets of this video into a single ZIP file.

    Supports filtering to avoid packaging unwanted multi-gigabyte raw files.

    """

    import zipfile

    import tempfile



    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")



    # Prepare temporary file for the zip archive

    temp_zip = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")

    temp_zip_path = temp_zip.name

    temp_zip.close()



    try:

        added_names = set()

        with zipfile.ZipFile(temp_zip_path, "w", zipfile.ZIP_DEFLATED) as zf:

            def add_file_safe(file_path: Optional[str or Path], archive_name: str):

                if not file_path:

                    return

                p = Path(file_path)

                if p.exists() and p.is_file() and archive_name not in added_names:

                    zf.write(p, arcname=archive_name)

                    added_names.add(archive_name)



            # 1. Transcript files

            if include_subtitles:

                if video.transcript_path:

                    add_file_safe(video.transcript_path, "transcript/transcript.json")

                cand_trans_dir = OUTPUT_DIR / f"transcript_{video_id}"

                if cand_trans_dir.exists():

                    for f in cand_trans_dir.glob("transcript*.*"):

                        add_file_safe(f, f"transcript/{f.name}")



            # 2. Translation files (translation_vi, translation_zh, etc.)

            possible_trans_dirs = [

                OUTPUT_DIR / f"transcript_{video_id}",

                OUTPUT_DIR / f"video_{video_id}",

            ]

            if video.transcript_path and os.path.exists(os.path.dirname(video.transcript_path)):

                possible_trans_dirs.append(Path(os.path.dirname(video.transcript_path)))



            if include_subtitles:

                for t_dir in possible_trans_dirs:

                    if t_dir.exists():

                        for f in t_dir.glob("translation_*.json"):

                            add_file_safe(f, f"translations/{f.name}")

                        for f in t_dir.glob("subtitle_config_*.json"):

                            add_file_safe(f, f"subtitles/{f.name}")



                # 3. Subtitles (.srt, .vtt, .ass)

                if video.subtitle_path:

                    add_file_safe(video.subtitle_path, f"subtitles/{Path(video.subtitle_path).name}")

                for t_dir in possible_trans_dirs:

                    if t_dir.exists():

                        for f in t_dir.glob("subtitles_*.*"):

                            add_file_safe(f, f"subtitles/{f.name}")



            # 4. Dubbed audio files & TTS audio

            if include_audio:

                if video.dubbed_audio_path:

                    add_file_safe(video.dubbed_audio_path, f"audio/{Path(video.dubbed_audio_path).name}")

                tts_dir = OUTPUT_DIR / f"tts_{video_id}"

                if tts_dir.exists():

                    for f in tts_dir.glob("*.wav"):

                        add_file_safe(f, f"audio/{f.name}")

                    for f in tts_dir.glob("*.mp3"):

                        add_file_safe(f, f"audio/{f.name}")

                audio_dir = OUTPUT_DIR / f"audio_{video_id}"

                if audio_dir.exists():

                    for f in audio_dir.glob("*.wav"):

                        add_file_safe(f, f"audio/{f.name}")



            # 5. Final rendered MP4 video(s)

            if include_video:

                if video.output_path:

                    add_file_safe(video.output_path, f"video/{Path(video.output_path).name}")

                vid_dir = OUTPUT_DIR / f"video_{video_id}"

                if vid_dir.exists():

                    for f in vid_dir.glob("dubbed_*.mp4"):

                        add_file_safe(f, f"video/{f.name}")



            # 6. Original video

            if include_original:

                if video.original_path:

                    add_file_safe(video.original_path, f"video/original_{Path(video.original_path).name}")

                for f in UPLOAD_DIR.glob(f"{video_id}_*"):

                    if f.is_file() and f.suffix.lower() in [".mp4", ".mov", ".avi", ".mkv", ".webm"]:

                        add_file_safe(f, f"video/original_{f.name}")



        def cleanup_temp():

            try:

                if os.path.exists(temp_zip_path):

                    os.remove(temp_zip_path)

            except Exception:

                pass



        background_tasks.add_task(cleanup_temp)



        safe_title = re.sub(r'[\\/*?:"<>|#%\s]+', '_', (video.title or video.original_filename or f"video_{video_id}").strip()).strip('._ ')

        zip_filename = f"{safe_title}_all_assets.zip"



        return FileResponse(

            temp_zip_path,

            media_type="application/zip",

            filename=zip_filename,

            headers={"Content-Disposition": f'attachment; filename="{zip_filename}"'}

        )

    except Exception as e:

        if os.path.exists(temp_zip_path):

            try:

                os.remove(temp_zip_path)

            except Exception:

                pass

        logger.error(f"Failed to generate asset zip for video #{video_id}: {e}")

        raise HTTPException(500, f"Failed to generate asset ZIP: {str(e)}")





@router.post("/{video_id}/generate-hls")

async def generate_video_hls_stream(

    video_id: int,

    payload: Dict[str, Any] = Body(default={}),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """

    Step 6 (Review & Export): Trigger adaptive multi-bitrate HLS encoding and S3 upload

    with real-time telemetry (step: 'export').

    """

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

    target_lang = payload.get("language") or (config.target_language if config else video.target_language) or "vi"

    qualities = payload.get("qualities") or ["240p", "360p", "720p", "1080p"]



    # Redis Lock

    lock_key = f"lock:video:{video_id}:step:export"

    r = None

    try:

        from app.core.config import REDIS_URL

        import redis

        r = redis.Redis.from_url(REDIS_URL)

        acquired = r.set(lock_key, "active", nx=True, ex=1800)

        if not acquired:

            raise HTTPException(

                status.HTTP_409_CONFLICT,

                "HLS export stream generation is already running for this video."

            )

    except HTTPException:

        raise

    except Exception as re_err:

        logger.warning(f"Could not check Redis lock: {re_err}")



    try:

        from app.services.job_service import JobService

        from app.tasks.video_tasks import task_generate_hls_stream

        job_service = JobService(db)

        job = job_service.create_job(

            video_id=video_id,

            triggered_by=user_id,

            config={

                "language": target_lang,

                "qualities": qualities,

                "mode": "single_step",

                "step": "export"

            },

            step="export"

        )



        task = task_generate_hls_stream.delay(

            video_id, user_id, target_lang, qualities, str(job.id)

        )



        job_cfg = job.config_json or {}

        if isinstance(job_cfg, str):

            try:

                job_cfg = json.loads(job_cfg)

            except Exception:

                job_cfg = {}

        job_cfg["celery_task_id"] = task.id

        job.config_json = job_cfg

        db.commit()



        return {

            "status": "processing",

            "video_id": video_id,

            "job_id": str(job.id),

            "celery_task_id": task.id,

            "step": "export",

            "message": "HLS streaming generation dispatched to worker"

        }

    except Exception as err:

        if r:

            try:

                r.delete(lock_key)

            except Exception:

                pass

        logger.error(f"Failed to dispatch HLS task for video {video_id}: {err}")

        raise HTTPException(500, f"Failed to dispatch HLS generation: {str(err)}")





# ============================================================

# PLAYBACK (HLS Streaming)

# ============================================================



@router.get("/{video_id}/play", response_model=PlaybackInfoResponse)

async def get_playback_info(

    video_id: int,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get HLS playback URL for a completed video."""

    video, project = get_video_with_access(video_id, user_id, db, required_role="viewer")

    

    if video.status != VideoStatus.COMPLETED.value:

        raise HTTPException(400, "Video is not ready for playback")

    

    config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

    if not config:

        raise HTTPException(404, "Pipeline config not found")

    

    s3_key = f"videos/{video_id}/hls/{config.target_language}/master.m3u8"

    hls_url = storage_manager.generate_presigned_url(

        s3_key=s3_key,

        expires_in=86400,

        response_content_type="application/x-mpegURL",

    )

    if not hls_url:

        s3_endpoint = os.getenv("S3_ENDPOINT_URL", "")

        if s3_endpoint:

            hls_url = f"{s3_endpoint.rstrip('/')}/{AWS_S3_BUCKET}/{s3_key}"

        else:

            hls_url = f"https://{AWS_S3_BUCKET}.s3.{AWS_REGION}.amazonaws.com/{s3_key}"

    

    subtitle_urls = {}

    if video.subtitle_path and os.path.exists(video.subtitle_path):

        subtitle_urls[config.target_language] = f"/api/videos/{video_id}/subtitles/{config.target_language}"

    

    return PlaybackInfoResponse(

        hls_url=hls_url,

        qualities=["360p", "720p", "1080p", "2k", "4k"],

        metadata={

            "title": video.title,

            "duration": video.duration,

            "target_language": config.target_language,

            "video_id": video_id

        },

        subtitle_urls=subtitle_urls

    )





# ============================================================

# JOB STATUS ENDPOINTS

# ============================================================



@router.get("/jobs/{job_id}/status", response_model=JobStatusResponse)

async def get_job_status(

    job_id: str,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    try:

        job_uuid = uuid.UUID(job_id)

    except ValueError:

        raise HTTPException(400, "Invalid job ID format")

    

    job_service = JobService(db)

    job = job_service.get_job(job_uuid)

    

    if not job:

        raise HTTPException(404, "Job not found")

    

    # Verify user has access to the video

    video = db.query(Video).filter(Video.id == job.video_id).first()

    if video:

        has_access, _ = check_user_project_access(video.project_id, user_id, db, required_role="viewer")

        if not has_access:

            raise HTTPException(403, "You don't have access to this job")

    

    status = job_service.get_job_status(job_uuid)

    return status





@router.get("/jobs/{job_id}/celery-status")

async def get_celery_status(

    job_id: str,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get Celery task status for a job."""

    try:

        job_uuid = uuid.UUID(job_id)

    except ValueError:

        raise HTTPException(400, "Invalid job ID format")

    

    job_service = JobService(db)

    job = job_service.get_job(job_uuid)

    

    if not job:

        raise HTTPException(404, "Job not found")

    

    # Verify user has access

    video = db.query(Video).filter(Video.id == job.video_id).first()

    if video:

        has_access, _ = check_user_project_access(video.project_id, user_id, db, required_role="viewer")

        if not has_access:

            raise HTTPException(403, "You don't have access to this job")

    

    celery_task_id = job.config_json.get("celery_task_id") if job.config_json else None

    if not celery_task_id:

        return {"status": "no_celery_task", "message": "No Celery task associated with this job"}

    

    return check_task_status.delay(celery_task_id).get(timeout=5)





@router.get("/jobs/{job_id}/logs")

async def get_job_logs(

    job_id: str,

    limit: int = Query(100, ge=1, le=1000),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    try:

        job_uuid = uuid.UUID(job_id)

    except ValueError:

        raise HTTPException(400, "Invalid job ID format")

    

    job_service = JobService(db)

    job = job_service.get_job(job_uuid)

    

    if not job:

        raise HTTPException(404, "Job not found")

    

    # Verify user has access

    video = db.query(Video).filter(Video.id == job.video_id).first()

    if video:

        has_access, _ = check_user_project_access(video.project_id, user_id, db, required_role="viewer")

        if not has_access:

            raise HTTPException(403, "You don't have access to this job")

    

    logs = db.query(PipelineTaskLog).filter(

        PipelineTaskLog.job_id == job_uuid

    ).order_by(PipelineTaskLog.created_at.desc()).limit(limit).all()

    

    return [

        {

            "step": log.step_name,

            "status": log.status,

            "log_output": log.log_output,

            "error_trace": log.error_trace,

            "duration_ms": log.duration_ms,

            "created_at": log.created_at.isoformat()

        }

        for log in logs

    ]





@router.post("/jobs/{job_id}/cancel", response_model=JobCancelResponse)

async def cancel_job(

    job_id: str,

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    try:

        job_uuid = uuid.UUID(job_id)

    except ValueError:

        raise HTTPException(400, "Invalid job ID format")

    

    job_service = JobService(db)

    job = job_service.get_job(job_uuid)

    

    if not job:

        raise HTTPException(404, "Job not found")

    

    # Verify user has access

    video = db.query(Video).filter(Video.id == job.video_id).first()

    if video:

        has_access, _ = check_user_project_access(video.project_id, user_id, db, required_role="editor")

        if not has_access:

            raise HTTPException(403, "You don't have access to this job")

    

    if job.status in [JobStatus.COMPLETED.value, JobStatus.FAILED.value]:

        raise HTTPException(400, f"Job is already {job.status}")

    

    if job.config_json and job.config_json.get("celery_task_id"):

        try:

            from celery.result import AsyncResult

            from app.tasks.celery_app import celery_app

            task = AsyncResult(job.config_json["celery_task_id"], app=celery_app)

            task.revoke(terminate=True)

            logger.info(f"Revoked Celery task: {job.config_json['celery_task_id']}")

        except Exception as e:

            logger.warning(f"Could not revoke Celery task: {e}")

    

    job_service.update_job_status(job.id, JobStatus.CANCELLED, error_message="Cancelled by user")

    

    return JobCancelResponse(status="cancelled", job_id=job_id, message="Job cancelled successfully")



# Add this to video_routes.py after the extract_audio endpoint



@router.post("/{video_id}/audio/separate")

async def separate_audio(

    video_id: int,

    model_name: Optional[str] = Query(None, description="Demucs model: htdemucs, htdemucs_ft, or mdx_extra"),

    db: Session = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """

    Separate audio into vocal and BGM tracks using Demucs.

    - Vocal track: Used for STT and voice cloning

    - BGM track: Used for background music in dubbing

    """

    video, project = get_video_with_access(video_id, user_id, db, required_role="editor")

    

    # Check if audio exists

    audio_path = video.extracted_vocal_path

    if not audio_path or not os.path.exists(audio_path):

        raise HTTPException(400, "Audio not extracted yet. Use POST /audio/extract first")

    

    # Resolve demucs model from query or pipeline config

    config = db.query(VideoPipelineConfig).filter(VideoPipelineConfig.video_id == video_id).first()

    selected_model = model_name or (config.demucs_model if config and getattr(config, "demucs_model", None) else "htdemucs")

    if selected_model not in ("htdemucs", "htdemucs_ft", "mdx_extra"):

        selected_model = "htdemucs"

    validate_model_access(user_id, selected_model)



    audio_service = AudioService()

    

    output_dir = OUTPUT_DIR / f"audio_{video_id}"

    output_dir.mkdir(parents=True, exist_ok=True)

    

    try:

        # Separate vocal and BGM

        vocal_path, bgm_path = audio_service.separate_vocal_bgm(audio_path, str(output_dir), model_name=selected_model)

        

        # ✅ Save both paths to the video record

        video.extracted_vocal_path = vocal_path

        video.background_music_path = bgm_path

        db.commit()



        # Upload separated stems to Object Storage for persistence

        try:

            if vocal_path and os.path.exists(vocal_path):

                storage_manager.upload_file(vocal_path, f"audio/{video_id}/vocals.wav", "audio/wav")

            if bgm_path and os.path.exists(bgm_path):

                storage_manager.upload_file(bgm_path, f"audio/{video_id}/no_vocals.wav", "audio/wav")

            logger.info(f"Uploaded separated audio stems to Object Storage for video {video_id}")

        except Exception as s3_err:

            logger.warning(f"Could not upload separated audio stems to Object Storage: {s3_err}")

        

        logger.info(f" Audio separated for video {video_id}")

        logger.info(f"   Vocal track: {vocal_path}")

        logger.info(f"   BGM track: {bgm_path}")

        

        return {

            "video_id": video_id,

            "status": "completed",

            "vocal_path": vocal_path,

            "bgm_path": bgm_path,

            "message": "Audio separated successfully"

        }

    except Exception as e:

        logger.error(f" Audio separation failed: {e}")

        raise HTTPException(500, f"Audio separation failed: {str(e)}")





# ============================================================

# VIDEO UNDERSTANDING: CHAPTERS & DOCUMENTS

# ============================================================



@router.get("/{video_id}/chapters", response_model=List[VideoChapterResponse])

def get_video_chapters(

    video_id: int,

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Retrieve all structured chapters for a video."""

    service = VideoUnderstandingService(db=db)

    return service.get_chapters(video_id)





@router.post("/{video_id}/chapters/generate", response_model=List[VideoChapterResponse])

def generate_video_chapters(

    video_id: int,

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Generate or regenerate structured timeline chapters from transcript segments."""

    service = VideoUnderstandingService(db=db)

    try:

        return service.generate_chapters(video_id)

    except ValueError as e:

        raise HTTPException(404, str(e))

    except Exception as e:

        logger.error(f"Failed to generate chapters for video {video_id}: {e}")

        raise HTTPException(500, f"Chapter generation failed: {str(e)}")





@router.post("/{video_id}/intelligence/generate")

def generate_video_intelligence(

    video_id: int,

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Unified generation: LLM semantic chapters, executive summary and structured analysis."""

    service = VideoUnderstandingService(db=db)

    try:

        return service.generate_intelligence(video_id)

    except ValueError as e:

        raise HTTPException(404, str(e))

    except Exception as e:

        logger.error(f"Failed to generate intelligence for video {video_id}: {e}")

        raise HTTPException(500, f"Intelligence generation failed: {str(e)}")







@router.get("/{video_id}/documents", response_model=List[VideoDocumentResponse])

def get_video_documents(

    video_id: int,

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Retrieve all generated documents for a video."""

    service = VideoUnderstandingService(db=db)

    return service.get_documents(video_id)





@router.post("/{video_id}/documents/generate", response_model=VideoDocumentResponse)

def generate_video_document(

    video_id: int,

    doc_type: str = Query("markdown", regex="^(markdown|summary|timeline)$"),

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Generate structured markdown summary & timeline document for video."""

    service = VideoUnderstandingService(db=db)

    try:

        return service.generate_document(video_id, doc_type=doc_type)

    except ValueError as e:

        raise HTTPException(404, str(e))

    except Exception as e:

        logger.error(f"Failed to generate document for video {video_id}: {e}")

        raise HTTPException(500, f"Document generation failed: {str(e)}")





@router.get("/{video_id}/documents/{doc_id}", response_model=VideoDocumentResponse)

def get_video_document(

    video_id: int,

    doc_id: int,

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Retrieve a specific document by ID."""

    service = VideoUnderstandingService(db=db)

    doc = service.get_document(video_id, doc_id)

    if not doc:

        raise HTTPException(404, f"Document {doc_id} not found for video {video_id}")

    return doc





@router.get("/{video_id}/documents/export/docx")

def export_video_summary_docx(

    video_id: int,

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Export formatted Executive Summary and Chapters to Microsoft Word (.docx)."""

    service = VideoUnderstandingService(db=db)

    try:

        docx_bytes = service.export_summary_docx(video_id)

        from fastapi.responses import Response

        import urllib.parse

        filename = f"video_{video_id}_summary_report.docx"

        encoded_filename = urllib.parse.quote(filename)

        safe_ascii = filename.encode("ascii", "ignore").decode("ascii").strip() or f"transcript_{video_id}.docx"
        return Response(
            content=docx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_ascii}"; filename*=UTF-8\'\'{encoded_filename}'
            }
        )

    except ValueError as e:

        raise HTTPException(404, str(e))

    except Exception as e:

        logger.error(f"Failed to export docx for video {video_id}: {e}")

        raise HTTPException(500, f"Docx export failed: {str(e)}")





@router.get("/{video_id}/search")

def search_video_transcript(

    video_id: int,

    q: str = Query(..., min_length=1, description="Search query"),

    limit: int = Query(20, ge=1, le=50),

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Semantic and lexical search across video transcript with timestamped results."""

    service = VideoUnderstandingService(db=db)

    return service.search_transcript(video_id, query=q, limit=limit)





@router.get("/projects/{project_id}/semantic-search")

def search_project_transcripts_endpoint(

    project_id: int,

    q: str = Query(..., min_length=1, description="Search query across all project videos"),

    limit: int = Query(25, ge=1, le=50),

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Private semantic search across transcripts of videos in a user project."""

    service = VideoUnderstandingService(db=db)

    return service.search_project_transcripts(project_id=project_id, query=q, user_id=user_id, limit=limit)





@router.get("/{video_id}/chat/history")

def get_video_chat_history_endpoint(

    video_id: int,

    limit: int = Query(50, ge=1, le=100),

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Get conversation history of AI Q&A with video transcript (private to user)."""

    get_video_with_access(video_id, user_id, db)

    service = VideoUnderstandingService(db=db)

    return service.get_chat_history(video_id=video_id, user_id=user_id, limit=limit)





@router.delete("/{video_id}/chat/history")

def clear_video_chat_history_endpoint(

    video_id: int,

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """Clear conversation history of AI Q&A for this video (private to user)."""

    get_video_with_access(video_id, user_id, db)

    service = VideoUnderstandingService(db=db)

    cleared = service.clear_chat_history(video_id=video_id, user_id=user_id)

    return {"success": cleared, "video_id": video_id}





@router.post("/{video_id}/chat")

def chat_with_video_endpoint(

    video_id: int,

    payload: VideoChatRequest,

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """

    RAG & LLM Q&A Chatbot for video:

    Retrieves context-augmented transcript citations and responds with interactive timestamps.

    """

    get_video_with_access(video_id, user_id, db)

    service = VideoUnderstandingService(db=db)

    try:

        return service.chat_with_video(

            video_id=video_id,

            user_id=user_id,

            message=payload.message,

            chat_history=payload.chat_history,

            model_name=payload.model_name,

            tone=payload.tone,

        )

    except ValueError as e:

        raise HTTPException(404, str(e))

    except Exception as e:

        logger.error(f"Chat failed for video {video_id}: {e}")

        raise HTTPException(500, f"Chat processing failed: {str(e)}")





@router.post("/{video_id}/explain-definition")

@router.post("/{video_id}/explain-term")

def explain_term_endpoint(

    video_id: int,

    payload: VideoExplainTermRequest,

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """

    LLM Specialized Concept & Terminology Explanation:

    Extracts relevant transcript context around a technical term and generates an educational explanation.

    """

    get_video_with_access(video_id, user_id, db)

    service = VideoUnderstandingService(db=db)

    try:

        return service.explain_term(

            video_id=video_id,

            term=payload.term,

            timestamp=payload.timestamp,

            user_id=user_id,

        )

    except ValueError as e:

        raise HTTPException(404, str(e))

    except Exception as e:

        logger.error(f"Explain term failed for video {video_id}: {e}")

        raise HTTPException(500, f"Explain term failed: {str(e)}")






@router.post("/projects/{project_id}/chat")

def chat_with_project_endpoint(

    project_id: int,

    payload: VideoChatRequest,

    db: DatabaseSession = Depends(get_db),

    user_id: int = Depends(get_current_user_id),

):

    """

    Workspace-Wide RAG Q&A:

    Answers questions across ALL videos in a project/workspace with clickable video timestamp links.

    """

    service = VideoUnderstandingService(db=db)

    try:

        return service.chat_with_project(

            project_id=project_id,

            user_id=user_id,

            message=payload.message,

            model_name=payload.model_name,

            tone=payload.tone,

        )

    except ValueError as e:

        raise HTTPException(404, str(e))

    except Exception as e:

        logger.error(f"Project chat failed for project {project_id}: {e}")

        raise HTTPException(500, f"Project chat failed: {str(e)}")









