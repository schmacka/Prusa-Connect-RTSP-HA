import os
import cv2
import requests
import time
import json
from datetime import datetime
import glob

# Number of times / delay to retry the initial camera connection at startup.
# Cameras and networking are often not ready the instant the add-on boots, so we
# retry instead of exiting immediately (which forced a manual restart).
CONNECT_RETRIES = int(os.environ.get("CONNECT_RETRIES", "12"))
CONNECT_RETRY_DELAY = int(os.environ.get("CONNECT_RETRY_DELAY", "10"))

# Get configuration from ENV or set default values
TOKEN = os.environ.get("TOKEN", "YOUR_TOKEN_HERE")
FINGERPRINT = os.environ.get("FINGERPRINT", "YOUR_FINGERPRINT_HERE")
RTSP_URL = os.environ.get("RTSP_URL")
PRUSA_URL = "https://camera-service.prusa3d.com/v1/snapshot"
MAX_UPLOAD_BYTES = 1_000_000  # Prusa answers 413 above 1 MB
MIN_UPLOAD_INTERVAL = 10  # Prusa allows 6 uploads per minute per camera

# Upload frequency configuration (in seconds)
# Clamped here, not in the config.yaml schema: a stricter schema would stop the
# add-on from starting for everyone who still has the old default of 5 saved.
UPLOAD_INTERVAL = max(MIN_UPLOAD_INTERVAL, int(os.environ.get("UPLOAD_INTERVAL", "10")))

# When uploads keep failing (e.g. printer offline in Prusa Connect, which rejects
# snapshots until the printer reconnects), progressively slow down instead of
# hammering the endpoint and flooding the log every UPLOAD_INTERVAL seconds.
OFFLINE_BACKOFF_THRESHOLD = int(os.environ.get("OFFLINE_BACKOFF_THRESHOLD", "3"))  # consecutive failures before backing off
OFFLINE_BACKOFF_MAX = int(os.environ.get("OFFLINE_BACKOFF_MAX", "300"))            # max seconds between attempts while backed off

# Timelapse configuration
ENABLE_TIMELAPSE = os.environ.get("ENABLE_TIMELAPSE", "false").lower() == "true"
TIMELAPSE_SAVE_INTERVAL = int(os.environ.get("TIMELAPSE_SAVE_INTERVAL", "30"))  # Save frame every X seconds
TIMELAPSE_DIR = os.environ.get("TIMELAPSE_DIR", "timelapse_frames")
TIMELAPSE_FPS = int(os.environ.get("TIMELAPSE_FPS", "24"))  # FPS for timelapse video

# MQTT configuration (auto-detected from Home Assistant)
MQTT_HOST = os.environ.get("MQTT_HOST")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER")
MQTT_PASS = os.environ.get("MQTT_PASS")
CAMERA_NAME = os.environ.get("CAMERA_NAME", "Printer Camera")
CAMERA_SLUG = os.environ.get("CAMERA_SLUG", "printer_camera").lower().replace(" ", "_")

# MQTT client setup
mqtt_client = None
mqtt_connected = False

if MQTT_HOST:
    try:
        import paho.mqtt.client as paho_mqtt

        MQTT_IMAGE_TOPIC = f"prusa_connect_rtsp/{CAMERA_SLUG}/image"
        MQTT_AVAIL_TOPIC = f"prusa_connect_rtsp/{CAMERA_SLUG}/availability"
        MQTT_DISCOVERY_TOPIC = f"homeassistant/camera/prusa_rtsp_{CAMERA_SLUG}/config"

        def on_mqtt_connect(client, userdata, flags, rc):
            global mqtt_connected
            if rc == 0:
                mqtt_connected = True
                print(f"📡 MQTT connected to {MQTT_HOST}:{MQTT_PORT}")
                # Publish availability
                client.publish(MQTT_AVAIL_TOPIC, "online", retain=True)
                # Publish HA MQTT discovery config
                discovery_payload = json.dumps({
                    "name": CAMERA_NAME,
                    "unique_id": f"prusa_rtsp_{CAMERA_SLUG}",
                    "topic": MQTT_IMAGE_TOPIC,
                    "availability_topic": MQTT_AVAIL_TOPIC,
                    "device": {
                        "identifiers": [f"prusa_connect_rtsp_{CAMERA_SLUG}"],
                        "name": CAMERA_NAME,
                        "manufacturer": "Prusa Connect RTSP",
                    },
                })
                client.publish(MQTT_DISCOVERY_TOPIC, discovery_payload, retain=True)
                print(f"📡 MQTT discovery published for {CAMERA_NAME}")
            else:
                print(f"⚠️ MQTT connection failed with code {rc}")

        def on_mqtt_disconnect(client, userdata, rc):
            global mqtt_connected
            mqtt_connected = False
            if rc != 0:
                print(f"⚠️ MQTT disconnected unexpectedly (rc={rc}), will auto-reconnect")

        mqtt_client = paho_mqtt.Client()
        if MQTT_USER:
            mqtt_client.username_pw_set(MQTT_USER, MQTT_PASS)
        # Set Last Will and Testament
        mqtt_client.will_set(
            f"prusa_connect_rtsp/{CAMERA_SLUG}/availability",
            "offline",
            retain=True,
        )
        mqtt_client.on_connect = on_mqtt_connect
        mqtt_client.on_disconnect = on_mqtt_disconnect
        mqtt_client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
        mqtt_client.loop_start()
    except Exception as e:
        print(f"⚠️ MQTT setup failed: {e} - continuing without MQTT")
        mqtt_client = None
else:
    print("ℹ️ MQTT not configured - camera entity will not be available in Home Assistant")

# Check if RTSP_URL is set
if not RTSP_URL:
    print("❌ RTSP_URL is not set. Use: set RTSP_URL=rtsp://your-camera-url")
    exit(1)

# Check fingerprint format and convert if needed
if len(FINGERPRINT) == 40:  # SHA1 hex format
    print(f"🔍 Fingerprint (SHA1 hex): {FINGERPRINT}")
    # Keep as hex string - this might be the correct format
    fingerprint_header = FINGERPRINT
else:
    print(f"🔍 Fingerprint (custom): {FINGERPRINT}")
    fingerprint_header = FINGERPRINT

print(f"📊 Upload interval: {UPLOAD_INTERVAL} seconds")
print("🔄 New HTTP session for each frame (PrusaConnect fix)")
print("📷 New camera connection for each frame (fresh frames fix)")

def cleanup_timelapse_directory():
    """
    Cleans up the timelapse directory by removing all files
    """
    try:
        if os.path.exists(TIMELAPSE_DIR):
            files = glob.glob(os.path.join(TIMELAPSE_DIR, "*"))
            for file in files:
                os.remove(file)
            print(f"🗑️ Cleared timelapse directory: {TIMELAPSE_DIR}")
        else:
            print(f"⚠️ Timelapse directory does not exist: {TIMELAPSE_DIR}")
    except Exception as e:
        print(f"❌ Error clearing timelapse directory: {e}")

if ENABLE_TIMELAPSE:
    print(f"🎬 Timelapse enabled: saving every {TIMELAPSE_SAVE_INTERVAL}s, FPS: {TIMELAPSE_FPS}")
    # Create timelapse frames folder
    if not os.path.exists(TIMELAPSE_DIR):
        os.makedirs(TIMELAPSE_DIR)
        print(f"📁 Created folder: {TIMELAPSE_DIR}")

    # Count existing frames from previous sessions
    existing_frames = glob.glob(os.path.join(TIMELAPSE_DIR, "*.jpg"))
    if existing_frames:
        print(f"📂 Found {len(existing_frames)} existing timelapse frames from previous sessions")

def capture_frame_from_camera():
    """
    Captures a single frame from RTSP camera, opening and closing connection

    Returns:
        numpy.ndarray or None: Frame or None on error
    """
    cap = None
    try:
        # Open new camera connection, forcing FFMPEG backend to avoid GStreamer
        # missing RTSP plugin errors on Alpine-based containers.
        cap = cv2.VideoCapture(RTSP_URL, cv2.CAP_FFMPEG)
        if not cap.isOpened():
            print("❌ Cannot open RTSP camera")
            return None

        # Set buffer to minimum to get freshest frame
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

        # Skip first few frames to get the freshest one
        for _ in range(3):
            ret, frame = cap.read()
            if not ret:
                break

        # Get final frame
        ret, frame = cap.read()
        if ret:
            return frame
        else:
            print("❌ Cannot capture frame from camera")
            return None

    except Exception as e:
        print(f"❌ Error capturing frame: {e}")
        return None
    finally:
        # Always close camera connection
        if cap is not None:
            cap.release()

def shrink_to_upload_limit(frame, image_bytes):
    """
    Re-encodes a frame until its JPEG fits Prusa's upload limit

    Args:
        frame: OpenCV frame
        image_bytes: The frame's JPEG bytes, returned unchanged if they already fit

    Returns:
        bytes: JPEG image bytes, at most MAX_UPLOAD_BYTES long
    """
    scale = min(1, 1920 / frame.shape[1])
    while len(image_bytes) > MAX_UPLOAD_BYTES:
        if scale < 1:
            frame = cv2.resize(frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        _, jpeg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        image_bytes = jpeg.tobytes()
        scale = 0.75
    return image_bytes

def send_frame_to_prusa(image_bytes):
    """
    Sends frame to PrusaConnect using new HTTP session for each frame

    Args:
        image_bytes: JPEG image bytes

    Returns:
        tuple: (success: bool, status_code: int, response_text: str)
    """
    try:
        # Create new session for each frame (PrusaConnect fix)
        session = requests.Session()

        # Disable connection pooling to force new connection
        session.mount('https://', requests.adapters.HTTPAdapter(pool_connections=1, pool_maxsize=1))

        # CRITICAL: Add Content-Length header!
        content_length = len(image_bytes)

        # Prepare headers with Content-Length
        headers = {
            "content-type": "image/jpeg",
            "user-agent": "Prusa-Connect-RTSP-HA",
            "content-length": str(content_length),
            "fingerprint": fingerprint_header,
            "token": TOKEN,
            "connection": "close",  # Force connection close
        }

        # Send PUT request with raw image data
        response = session.put(PRUSA_URL, data=image_bytes, headers=headers, timeout=30)

        # Explicitly close session
        session.close()

        return True, response.status_code, response.text

    except Exception as e:
        return False, 0, str(e)

def save_timelapse_frame(frame, frame_count):
    """
    Saves frame to file for timelapse

    Args:
        frame: OpenCV frame
        frame_count: Frame number
    """
    try:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"frame_{frame_count:06d}_{timestamp}.jpg"
        filepath = os.path.join(TIMELAPSE_DIR, filename)

        # Resize frame for timelapse (optional)
        height, width = frame.shape[:2]
        if width > 1920:  # Reduce if too large
            new_width = 1920
            new_height = int(height * (new_width / width))
            frame = cv2.resize(frame, (new_width, new_height))

        cv2.imwrite(filepath, frame)
        return True
    except Exception as e:
        print(f"❌ Error saving timelapse frame: {e}")
        return False

def create_timelapse_video():
    """
    Creates timelapse video from saved frames using OpenCV
    """
    try:
        # Find all JPG files in timelapse folder
        image_files = sorted(glob.glob(os.path.join(TIMELAPSE_DIR, "*.jpg")))

        if len(image_files) < 2:
            print(f"⚠️ Not enough frames to create timelapse (found: {len(image_files)})")
            return False

        print(f"🎬 Creating timelapse from {len(image_files)} frames...")

        # Create timestamp for filename
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_filename = f"timelapse_{timestamp}.mp4"

        # Read first frame to check size
        first_frame = cv2.imread(image_files[0])
        if first_frame is None:
            print("❌ Cannot read first frame")
            return False

        height, width, _ = first_frame.shape
        print(f"📏 Frame size: {width}x{height}")

        # Configure VideoWriter
        # Try different codecs
        fourcc_options = [
            cv2.VideoWriter_fourcc(*'mp4v'),  # MP4
            cv2.VideoWriter_fourcc(*'XVID'),  # AVI
            cv2.VideoWriter_fourcc(*'MJPG'),  # Motion JPEG
        ]

        video_writer = None
        for fourcc in fourcc_options:
            try:
                video_writer = cv2.VideoWriter(output_filename, fourcc, TIMELAPSE_FPS, (width, height))
                if video_writer.isOpened():
                    print(f"✅ Codec configured successfully")
                    break
                else:
                    video_writer.release()
                    video_writer = None
            except:
                continue

        if video_writer is None:
            print("❌ Cannot configure VideoWriter")
            return False

        # Write frames to video
        print("🎥 Writing frames to video...")
        for i, image_file in enumerate(image_files):
            frame = cv2.imread(image_file)
            if frame is not None:
                # Ensure frame has correct size
                if frame.shape[:2] != (height, width):
                    frame = cv2.resize(frame, (width, height))
                video_writer.write(frame)

                # Show progress every 10 frames
                if i % 10 == 0:
                    print(f"   📝 Processed {i+1}/{len(image_files)} frames...")

        # Release VideoWriter
        video_writer.release()

        # Check if file was created
        if os.path.exists(output_filename):
            file_size = os.path.getsize(output_filename) / 1024 / 1024  # MB
            duration = len(image_files) / TIMELAPSE_FPS
            print(f"✅ Timelapse created: {output_filename}")
            print(f"📊 Duration: {duration:.1f}s at {TIMELAPSE_FPS} FPS")
            print(f"📊 File size: {file_size:.1f} MB")
            return True
        else:
            print("❌ Video file was not created")
            return False

    except Exception as e:
        print(f"❌ Error creating timelapse: {e}")
        return False

def cleanup_old_frames(max_frames=100000):
    """
    Removes oldest frames if there are too many

    Args:
        max_frames: Maximum number of frames to keep
    """
    try:
        image_files = sorted(glob.glob(os.path.join(TIMELAPSE_DIR, "*.jpg")))

        if len(image_files) > max_frames:
            files_to_remove = image_files[:-max_frames]  # Keep only last max_frames
            for file in files_to_remove:
                os.remove(file)
            print(f"🧹 Removed {len(files_to_remove)} old frames")

    except Exception as e:
        print(f"❌ Error cleaning up frames: {e}")

# Test camera connection, retrying so a not-yet-ready camera/network at boot
# doesn't force the user to manually restart the add-on.
print("🔌 Testing camera connection...")
test_frame = None
for attempt in range(1, CONNECT_RETRIES + 1):
    test_frame = capture_frame_from_camera()
    if test_frame is not None:
        break
    if attempt < CONNECT_RETRIES:
        print(f"⏳ Camera not reachable yet (attempt {attempt}/{CONNECT_RETRIES}). "
              f"Retrying in {CONNECT_RETRY_DELAY}s...")
        time.sleep(CONNECT_RETRY_DELAY)

if test_frame is None:
    print(f"❌ Cannot connect to RTSP camera after {CONNECT_RETRIES} attempts.")
    exit(1)

print("✅ Camera connection working. Starting frame upload...")

frame_count = 0
successful_uploads = 0
last_timelapse_save = 0
consecutive_failures = 0
backoff_active = False

try:
    while True:
        # Capture fresh frame from camera (new connection)
        frame = capture_frame_from_camera()
        if frame is None:
            print("⚠️ Frame capture error. Waiting...")
            time.sleep(5)
            continue

        current_time = time.time()

        # Save frame to timelapse if enabled
        if ENABLE_TIMELAPSE and (current_time - last_timelapse_save) >= TIMELAPSE_SAVE_INTERVAL:
            if save_timelapse_frame(frame, frame_count):
                last_timelapse_save = current_time

                # Clean up old frames occasionally
                if frame_count % 100 == 0:
                    cleanup_old_frames()

        # Encode frame to JPEG
        _, jpeg = cv2.imencode('.jpg', frame)

        # Convert to bytes (like in JS: Uint8Array.from(binary, (c2) => c2.charCodeAt(0)))
        image_bytes = jpeg.tobytes()

        # Publish frame to MQTT for Home Assistant camera entity
        if mqtt_client and mqtt_connected:
            try:
                mqtt_client.publish(MQTT_IMAGE_TOPIC, image_bytes, retain=False)
            except Exception as e:
                print(f"⚠️ MQTT publish failed: {e}")

        # Send frame using new HTTP session
        image_bytes = shrink_to_upload_limit(frame, image_bytes)
        success, status_code, response_text = send_frame_to_prusa(image_bytes)

        frame_count += 1

        if success and status_code == 200:
            successful_uploads += 1
            if backoff_active:
                print("✅ Uploads accepted again — resuming normal interval")
                backoff_active = False
            consecutive_failures = 0
            sleep_time = UPLOAD_INTERVAL
            print(f"📤 Frame #{frame_count} sent successfully. Size: {len(image_bytes)} bytes. Success: {successful_uploads}/{frame_count}")
        else:
            consecutive_failures += 1

            # Only log the detailed error while we're not yet in steady backoff,
            # so a persistently offline printer doesn't flood the log every tick.
            if not backoff_active:
                if success and status_code in (429, 503):
                    print(f"⚠️ Rate limited (HTTP {status_code})! Increase upload_interval (current: {UPLOAD_INTERVAL}s)")
                else:
                    print(f"⚠️ Upload error #{frame_count}: {status_code} - {response_text}")
                    if status_code == 401:
                        print("💡 Check if token and fingerprint are correct")
                    elif status_code == 403:
                        print("💡 Token unknown or expired, or fingerprint changed. A new token must be used "
                              "within 15 minutes; otherwise add the camera again in Prusa Connect")
                    elif status_code == 422:
                        print("💡 Token must be exactly 20 characters, fingerprint 16 to 64")
                    elif status_code == 400:
                        print("💡 Check data format - possible Content-Length issue")
                    elif not success:
                        print("💡 Connection error - check internet connection")

            if consecutive_failures >= OFFLINE_BACKOFF_THRESHOLD:
                # Exponential backoff, capped, so we stop hammering Prusa while it
                # keeps rejecting frames (typically because the printer is offline).
                sleep_time = min(
                    UPLOAD_INTERVAL * 2 ** (consecutive_failures - OFFLINE_BACKOFF_THRESHOLD + 1),
                    OFFLINE_BACKOFF_MAX,
                )
                if not backoff_active:
                    backoff_active = True
                    print(f"⏸️ Prusa Connect keeps rejecting frames (wrong token, or printer offline?). "
                          f"Backing off to up to {OFFLINE_BACKOFF_MAX}s between attempts until it recovers.")
            else:
                sleep_time = UPLOAD_INTERVAL

        time.sleep(sleep_time)

except KeyboardInterrupt:
    print("\n🛑 Stopped by user")

    # Create timelapse on exit if enabled
    if ENABLE_TIMELAPSE:
        print("🎬 Creating final timelapse...")
        if create_timelapse_video():
            # Only clean up frames after successful video creation
            print("🧹 Cleaning up frames after successful timelapse creation...")
            cleanup_timelapse_directory()

finally:
    # Clean up MQTT connection
    if mqtt_client:
        try:
            mqtt_client.publish(
                f"prusa_connect_rtsp/{CAMERA_SLUG}/availability",
                "offline",
                retain=True,
            )
            mqtt_client.loop_stop()
            mqtt_client.disconnect()
        except Exception:
            pass
    print("✅ Work completed")
