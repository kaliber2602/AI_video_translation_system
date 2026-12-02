# app/services/__init__.py
try:
    from .audio_service import AudioService
except Exception:
    AudioService = None

try:
    from .stt_service import STTService
except Exception:
    STTService = None

try:
    from .translation_service import TranslationService
except Exception:
    TranslationService = None

try:
    from .tts_aligner_service import TTSAlignerService
except Exception:
    TTSAlignerService = None

try:
    from .hls_service import convert_to_hls_adaptive, upload_hls_to_s3
except Exception:
    convert_to_hls_adaptive = None
    upload_hls_to_s3 = None

try:
    from .s3_service import upload_file, upload_hls_directory
except Exception:
    upload_file = None
    upload_hls_directory = None

try:
    from .job_service import JobService
except Exception:
    JobService = None

try:
    from .subtitle_service import SubtitleService
except Exception:
    SubtitleService = None

try:
    from .video_service import VideoService
except Exception:
    VideoService = None

try:
    from .export_service import ExportService
except Exception:
    ExportService = None

__all__ = [
    'AudioService',
    'STTService',
    'TranslationService',
    'TTSAlignerService',
    'convert_to_hls_adaptive',
    'upload_hls_to_s3',
    'upload_file',
    'upload_hls_directory',
    'JobService',
    'SubtitleService',
    'VideoService',
    'ExportService',
]
