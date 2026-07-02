import os
import time
import traceback
import requests
from utils.logger import setup_logger
from utils.timecode import parse_timecode
from email_monitor import fetch_clip_requests
from drive_uploader import upload_to_drive
from notifier import send_notification
from cookie_extractor import get_cookies_file
import yt_dlp
import subprocess

logger = setup_logger("videoWorker")

# ---------------------------------------------------------
#  VERSION CHECK
# ---------------------------------------------------------

def check_yt_dlp_version():
    """Log current yt-dlp version for debugging."""
    try:
        import pkg_resources
        current = pkg_resources.get_distribution("yt-dlp").version
        logger.info(f"yt-dlp version: {current}")
    except Exception as e:
        logger.warning(f"Could not determine yt-dlp version: {str(e)}")


# ---------------------------------------------------------
#  URL HEALTH CHECK
# ---------------------------------------------------------

def check_url_accessible(video_url: str, timeout: int = 5) -> bool:
    """
    Quick pre-flight check to verify URL is accessible before download attempt.
    Returns True if accessible, False otherwise.
    """
    try:
        logger.info(f"Checking URL accessibility: {video_url}")
        response = requests.head(video_url, timeout=timeout, allow_redirects=True)
        is_accessible = response.status_code < 400
        logger.info(f"URL status code: {response.status_code}")
        return is_accessible
    except requests.Timeout:
        logger.warning(f"URL check timeout for: {video_url}")
        return True  # Assume accessible, let yt-dlp handle it
    except Exception as e:
        logger.warning(f"URL check failed: {str(e)}")
        return True  # Assume accessible, let yt-dlp handle it


# ---------------------------------------------------------
#  HIGH QUALITY DOWNLOADER (yt-dlp modern 2026 version)
# ---------------------------------------------------------

def download_high_quality(video_url: str, output_dir: str, max_retries: int = 3) -> str:
    """
    Download highest-quality video (AV1/VP9 preferred, H.264 fallback).
    Includes retry logic with exponential backoff.
    
    Args:
        video_url: URL of the video to download
        output_dir: Directory to save the video
        max_retries: Number of retry attempts (default: 3)
        
    Returns:
        Path to the downloaded file
        
    Raises:
        yt_dlp.utils.DownloadError: If download fails after all retries
        ValueError: If URL is not accessible
    """

    os.makedirs(output_dir, exist_ok=True)
    cookies_file = get_cookies_file()

    ydl_opts = {
        "format": (
            "bestvideo[ext=webm][vcodec^=av01]+bestaudio[ext=webm]/"
            "bestvideo[ext=webm][vcodec^=vp9]+bestaudio[ext=webm]/"
            "bestvideo[ext=mp4][vcodec^=avc1]+bestaudio[ext=m4a]/"
            "best"
        ),
        "outtmpl": os.path.join(output_dir, "%(title)s.%(ext)s"),
        "youtube_client": "android",
        "concurrent_fragment_downloads": 5,
        "retries": 10,
        "fragment_retries": 10,
        "socket_timeout": 30,  # Timeout for stalled connections
        "throttled_rate": 1024 * 1024,
        "quiet": False,
        "no_warnings": False,
        "extractor_args": {  # Modern yt-dlp extractor options
            "youtube": {
                "skip": ["hls", "dash"],  # Skip streaming protocols, use direct download
                "player_client": ["web", "android"]  # Fallback order
            }
        },
        "http_headers": {  # ADD: More robust headers
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        },
        "force_generic_extractor": False,
    }

    if cookies_file:
        ydl_opts["cookiefile"] = cookies_file
        logger.info(f"Using cookies file: {cookies_file}")

    # Pre-flight check
    if not check_url_accessible(video_url):
        raise ValueError(f"URL not accessible: {video_url}")

    for attempt in range(1, max_retries + 1):
        try:
            logger.info(f"Starting high-quality download (attempt {attempt}/{max_retries}): {video_url}")
            
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(video_url, download=True)
                filepath = ydl.prepare_filename(info)

            logger.info(f"Download complete: {filepath}")
            return filepath

        except yt_dlp.utils.DownloadError as e:
            logger.warning(f"Download error (attempt {attempt}/{max_retries}): {str(e)}")
            if attempt < max_retries:
                wait_time = 2 ** attempt  # Exponential backoff: 2, 4, 8 seconds
                logger.info(f"Retrying in {wait_time} seconds...")
                time.sleep(wait_time)
            else:
                logger.error(f"Download failed after {max_retries} attempts")
                raise

        except yt_dlp.utils.ExtractorError as e:
            logger.warning(f"Extractor error (attempt {attempt}/{max_retries}): {str(e)}")
            if attempt < max_retries:
                wait_time = 2 ** attempt
                logger.info(f"Retrying in {wait_time} seconds...")
                time.sleep(wait_time)
            else:
                logger.error(f"Extractor failed after {max_retries} attempts")
                raise

        except Exception as e:
            logger.error(f"Unexpected error during download: {str(e)}")
            raise


# ---------------------------------------------------------
#  EMBEDDED CLIPPER (FFmpeg)
# ---------------------------------------------------------

def clip_video(input_path: str, start_time: str, end_time: str, label: str, output_dir: str) -> str:
    """
    Use ffmpeg to trim a clip from input_path between start_time and end_time.
    
    Args:
        input_path: Path to input video file
        start_time: Start timecode (HH:MM:SS or MM:SS format)
        end_time: End timecode (HH:MM:SS or MM:SS format)
        label: Label for the clip
        output_dir: Directory to save the clip
        
    Returns:
        Path to the output clip file
        
    Raises:
        ValueError: If end_time is not greater than start_time
        subprocess.CalledProcessError: If ffmpeg command fails
    """

    os.makedirs(output_dir, exist_ok=True)

    start_sec = parse_timecode(start_time)
    end_sec = parse_timecode(end_time)
    duration = end_sec - start_sec

    if duration <= 0:
        raise ValueError("End time must be greater than start time")

    base_name = os.path.splitext(os.path.basename(input_path))[0]
    safe_label = "".join(c for c in label if c.isalnum() or c in ("-", "_")).strip() or "clip"
    output_name = f"{base_name}_{safe_label}.mp4"
    output_path = os.path.join(output_dir, output_name)

    cmd = [
        "ffmpeg",
        "-y",
        "-ss", str(start_sec),
        "-i", input_path,
        "-t", str(duration),
        "-c", "copy",
        output_path,
    ]

    logger.info(f"Clipping video: {input_path}")
    logger.info(f"Command: {' '.join(cmd)}")

    try:
        result = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        logger.info(f"Clip created: {output_path}")
    except subprocess.CalledProcessError as e:
        stderr_output = e.stderr.decode(errors='ignore')
        logger.error(f"FFmpeg failed with return code {e.returncode}")
        logger.error(f"FFmpeg stderr: {stderr_output}")
        raise

    return output_path


# ---------------------------------------------------------
#  MAIN PIPELINE
# ---------------------------------------------------------

DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "downloads")
CLIP_DIR = os.getenv("CLIP_DIR", "clips")

def process_requests():
    """
    Main processing loop: fetch requests, download videos, create clips, upload to Drive.
    """
    logger.info("=" * 60)
    logger.info("Checking for new clip requests...")
    logger.info("=" * 60)
    
    # Check yt-dlp version on startup
    check_yt_dlp_version()
    
    requests = fetch_clip_requests()

    if not requests:
        logger.info("No new requests.")
        return

    logger.info(f"Found {len(requests)} request(s) to process")

    for idx, req in enumerate(requests, 1):
        request_id = req.get("id", f"unknown_{idx}")
        try:
            video_url = req["video_url"]
            start_time = req["start_time"]
            end_time = req["end_time"]
            label = req["label"]

            logger.info(f"[{request_id}] Processing ({idx}): {video_url} [{start_time} - {end_time}] ({label})")

            # 1. Download with retry logic
            logger.info(f"[{request_id}] Step 1: Downloading video...")
            downloaded_path = download_high_quality(video_url, DOWNLOAD_DIR, max_retries=3)

            # 2. Clip
            logger.info(f"[{request_id}] Step 2: Creating clip...")
            clip_path = clip_video(downloaded_path, start_time, end_time, label, CLIP_DIR)

            # 3. Upload
            logger.info(f"[{request_id}] Step 3: Uploading to Drive...")
            drive_url = upload_to_drive(clip_path)

            logger.info(f"[{request_id}] ✓ Completed successfully. Drive URL: {drive_url}")

            # 4. Notify (optional)
            try:
                send_notification("user@example.com", f"Clip ready: {label}", drive_url)
            except Exception as e:
                logger.warning(f"[{request_id}] Notification failed: {str(e)}")

        except Exception as e:
            logger.error(f"[{request_id}] ✗ Error processing request:")
            logger.error(traceback.format_exc())
            
            # Optionally notify user of failure
            try:
                send_notification("user@example.com", f"Clip failed: {label}", f"Error: {str(e)}")
            except Exception as notify_err:
                logger.warning(f"[{request_id}] Failed to send error notification: {str(notify_err)}")

    logger.info("=" * 60)
    logger.info("Batch processing complete")
    logger.info("=" * 60)


if __name__ == "__main__":
    process_requests()
