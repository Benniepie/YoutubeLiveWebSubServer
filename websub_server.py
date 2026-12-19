import os
import hmac
import hashlib
import threading
import time
import requests
import xml.etree.ElementTree as ET
from flask import Flask, request, Response
from database import NotificationDB
from notifiers import DiscordNotifier, WhatsAppNotifier, FacebookNotifier, EmailNotifier, PostizNotifier
from youtube_metadata import YouTubeMetadata
from notification_rules import NotificationRules
from security import require_google_ip, rate_limit
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# --- Configuration ---
# Load from environment variables (set in .env file)
YOUTUBE_CHANNEL_ID = os.getenv("YOUTUBE_CHANNEL_ID")
CALLBACK_URL_BASE = os.getenv("CALLBACK_URL_BASE")
# A secret key used to verify the authenticity of notifications.
# Keep this private.
SECRET_KEY = "a_very_secret_key_12345"

# --- Constants ---
HUB_URL = "https://pubsubhubbub.appspot.com/subscribe"
TOPIC_URL = f"https://www.youtube.com/xml/feeds/videos.xml?channel_id={YOUTUBE_CHANNEL_ID}"

# --- Flask Application ---
app = Flask(__name__)

# --- Initialize Database and Notifiers ---
db = NotificationDB()
discord = DiscordNotifier()
whatsapp = WhatsAppNotifier()
facebook = FacebookNotifier()
email = EmailNotifier()
postiz = PostizNotifier()
youtube = YouTubeMetadata()
notification_rules = NotificationRules(db)

from ghost_notifier import GhostNotifier

# Import Telegram for debug monitoring
from telegram_notifier import TelegramNotifier
telegram_debug = TelegramNotifier(use_test_bot=True)  # Use test bot for monitoring

# --- Locking Mechanism & State Events ---
video_locks = {}
video_locks_mutex = threading.Lock()

# Event to signal when the hub successfully verifies the subscription
verification_received = threading.Event()

# In-memory cache for the poller to avoid reprocessing the same videos
poller_cache = {}

def get_video_lock(video_id):
    with video_locks_mutex:
        if video_id not in video_locks:
            video_locks[video_id] = threading.Lock()
        return video_locks[video_id]

# Initialize Ghost Notifier
ghost = GhostNotifier()

def trigger_postiz_and_ghost(video_data):
    """
    Trigger Postiz and Ghost notifications if not already sent.
    """
    video_id = video_data['video_id']
    print(f"  - Checking Integration Triggers for video {video_id}...")
    
    # Check delivery status to avoid duplicates
    delivery_status = db.get_delivery_status(video_id)
    
    # --- Postiz Handler ---
    already_processed_postiz = any(d['platform'].startswith('postiz') for d in delivery_status)
    
    if not already_processed_postiz:
        print(f"  - Sending Postiz notifications for {video_id}...")
        try:
            results = postiz.send_notification(video_data)
            
            for platform, result in results.items():
                status = 'success' if result['success'] else 'failed'
                error = result.get('error')
                response = result.get('response')
                
                db.mark_delivered(
                    video_id, 
                    f"postiz_{platform}", 
                    status, 
                    response, 
                    error
                )
                
                if status == 'success':
                    print(f"    ✅ Postiz ({platform}): Sent")
                else:
                    print(f"    ❌ Postiz ({platform}): Failed - {error}")
                    
        except Exception as e:
            print(f"    ❌ Postiz Error: {e}")
            import traceback
            traceback.print_exc()
    else:
        print(f"    ℹ️  Postiz already processed for {video_id}. Skipping.")

    # --- Ghost Handler ---
    already_processed_ghost = any(d['platform'] == 'ghost' for d in delivery_status)
    
    if not already_processed_ghost:
        print(f"  - Sending Ghost notification for {video_id}...")
        try:
            result = ghost.send_notification(video_data)
            status = 'success' if result['success'] else 'failed'
            error = result.get('error')
            response = result.get('response')
            
            db.mark_delivered(
                video_id, 
                'ghost', 
                status, 
                response, 
                error
            )
            
            if status == 'success':
                 # If "already_exists", it's a success but we didn't create a new one.
                 msg = "Sent"
                 if result.get('message') == 'Post already exists':
                     msg = "Skipped (Already Exists)"
                 print(f"    ✅ Ghost: {msg}")
            else:
                 print(f"    ❌ Ghost: Failed - {error}")
                 
        except Exception as e:
             print(f"    ❌ Ghost Error: {e}")
             import traceback
             traceback.print_exc()
    else:
         print(f"    ℹ️  Ghost already processed for {video_id}. Skipping.")


def process_single_entry(entry, raw_xml_string):
    """
    Extracts data from a single XML <entry>, saves it, and triggers processing.
    Shared by both the webhook POST handler and the polling fallback.
    """
    ns = {
        'atom': 'http://www.w3.org/2005/Atom',
        'yt': 'http://www.youtube.com/xml/schemas/2015'
    }
    title = entry.find('atom:title', ns).text
    video_id = entry.find('yt:videoId', ns).text
    channel_id = entry.find('yt:channelId', ns).text
    video_url = entry.find('atom:link', ns).attrib['href']
    published_time = entry.find('atom:published', ns).text
    updated_time = entry.find('atom:updated', ns).text
    
    # Try to get author info
    author = entry.find('atom:author', ns)
    author_name = author.find('atom:name', ns).text if author is not None else None
    author_uri = author.find('atom:uri', ns).text if author is not None else None

    # Prepare video data
    video_data = {
        'video_id': video_id,
        'channel_id': channel_id,
        'title': title,
        'video_url': video_url,
        'published_time': published_time,
        'updated_time': updated_time,
        'author_name': author_name,
        'author_uri': author_uri,
        'is_live_stream': 'LIVE' in title.upper()
    }

    print(f"  - Title: {title}")
    print(f"  - Video ID: {video_id}")
    
    # Save to database
    video_id_result, is_new, event_type = db.save_notification(video_data, raw_xml_string)
    
    print(f"  - Event Type: {event_type}")
    print(f"  - Is New: {is_new}")
    
    # Dispatch to processing function
    process_video_event(video_data, raw_xml_string, event_type, is_new)


# --- Core Logic ---
def process_video_event(video_data, raw_xml, event_type, is_new, retry_count=0):
    """
    Process a video notification with locking and retry logic.
    """
    video_id = video_data['video_id']

    # Acquire lock for this video to prevent race conditions (Issue 2)
    lock = get_video_lock(video_id)
    # Use timeout to prevent indefinite hanging
    if not lock.acquire(timeout=30):
        print(f"  ❌ Could not acquire lock for {video_id}, skipping concurrent processing.")
        return

    try:
        print(f"  - Processing event for video {video_id} (Attempt {retry_count})...")

        # Track processing steps for debug notification
        processing_log = []
        processing_log.append(f"📥 Event: {event_type}")
        processing_log.append(f"🆕 New: {'Yes' if is_new else 'No'}")
        if retry_count > 0:
            processing_log.append(f"🔄 Retry: {retry_count}")

        # Fetch metadata with YouTube API
        print(f"  - Fetching metadata with YouTube API (Attempt {retry_count})...")
        youtube_details = youtube.get_video_details(video_id)

        # Issue 1: Retry logic for missing scheduled start time on new videos
        if is_new and retry_count == 0:
            should_retry = False
            if not youtube_details:
                should_retry = True
            elif not youtube_details.get('scheduled_start_time'):
                 should_retry = True

            if should_retry:
                print(f"  - No scheduled start time found for new video. Retrying in 60 seconds...")
                processing_log.append("⏳ Retrying in 60s (missing schedule)")

                # Release lock before scheduling retry
                lock.release()

                # Schedule retry in separate thread
                threading.Timer(60.0, process_video_event, args=[video_data, raw_xml, event_type, is_new, 1]).start()
                return

        if youtube_details:
            processing_log.append(f"✅ YouTube API: Success")

            # Update database with metadata
            metadata = {
                'scheduled_start_time': youtube_details.get('scheduled_start_time'),
                'live_status': youtube_details.get('live_status'),
                'duration': youtube_details.get('duration'),
                'view_count': youtube_details.get('view_count'),
                'like_count': youtube_details.get('like_count'),
                'is_live': youtube_details.get('is_live'),
                'was_live': youtube_details.get('was_live')
            }
            db.update_video_metadata(video_id, metadata)

            # Update video_data with accurate live detection
            actual_live_status = youtube_details.get('live_status', 'not_live')
            is_actually_live = actual_live_status in ['is_live', 'is_upcoming', 'was_live']

            print(f"    🔴 Live Status: {actual_live_status}")
            processing_log.append(f"🔴 Status: {actual_live_status}")

            if youtube_details.get('scheduled_start_time'):
                print(f"    📅 Scheduled: {youtube_details['scheduled_start_time']}")
                processing_log.append(f"📅 Scheduled: {youtube_details['scheduled_start_time']}")
            if youtube_details.get('actual_start_time'):
                print(f"    🔴 Started: {youtube_details['actual_start_time']}")
            if youtube_details.get('actual_end_time'):
                print(f"    ⏹️  Ended: {youtube_details['actual_end_time']}")
            if youtube_details.get('view_count'):
                print(f"    👁️  Views: {int(youtube_details['view_count']):,}")

            # Override title-based detection with YouTube API data
            video_data['is_live_stream'] = is_actually_live
            video_data['scheduled_start_time'] = youtube_details.get('scheduled_start_time')
            video_data['live_status'] = actual_live_status
            video_data['description'] = youtube_details.get('description')

            # --- Postiz & Ghost Integration ---
            if is_new:
                if retry_count == 0:
                    print("  - Scheduling Postiz/Ghost notification check in 60 seconds...")
                    threading.Timer(60.0, trigger_postiz_and_ghost, args=[video_data]).start()
                else:
                    trigger_postiz_and_ghost(video_data)
        else:
            print("    ⚠️  Failed to fetch YouTube API metadata")
            processing_log.append("❌ YouTube API: Failed")
            # Keep title-based detection as fallback
            if video_data.get('is_live_stream'):
                print("    ℹ️  Using title-based live stream detection as fallback")

        # Apply smart notification rules
        should_notify, notification_type = notification_rules.should_notify(
            video_data, event_type, is_new
        )

        # Build comprehensive debug message
        status_emoji = {
            'is_live': '🔴 LIVE NOW',
            'is_upcoming': '📅 SCHEDULED',
            'was_live': '📼 ENDED',
            'not_live': '📹 VIDEO'
        }.get(video_data.get('live_status', 'not_live'), '❓ UNKNOWN')

        debug_caption = f"<b>{video_data['title']}</b>\n\n"
        debug_caption += f"{status_emoji}\n"
        debug_caption += f"👤 {video_data.get('author_name')}\n\n"

        debug_caption += f"<b>📊 Processing Log:</b>\n"
        debug_caption += "\n".join(processing_log) + "\n\n"

        if should_notify:
            print(f"  - Sending Discord notification ({notification_type})...")
            processing_log.append(f"📤 Sending: {notification_type}")

            # Get formatted message
            message_data = notification_rules.get_notification_message(
                video_data, notification_type
            )

            if message_data:
                result = discord.send_notification(
                    video_data, notification_type, message_data
                )

                if result['success']:
                    print("    ✅ Discord notification sent!")
                    db.mark_delivered(video_id, 'discord', 'success', result.get('response'))
                    processing_log.append("✅ Discord: SENT")

                    debug_caption += f"<b>✅ USER NOTIFIED</b>\n"
                    debug_caption += f"Type: {notification_type}\n"
                    debug_caption += f"Platform: Discord\n\n"
                    debug_caption += f"<a href='{video_data['video_url']}'>Watch Video</a>"
                else:
                    print(f"    ❌ Discord failed: {result.get('error')}")
                    db.mark_delivered(video_id, 'discord', 'failed', error_message=result.get('error'))
                    processing_log.append(f"❌ Discord: FAILED")

                    debug_caption += f"<b>❌ NOTIFICATION FAILED</b>\n"
                    debug_caption += f"Type: {notification_type}\n"
                    debug_caption += f"Error: {result.get('error')[:100]}\n\n"
                    debug_caption += f"<a href='{video_data['video_url']}'>Watch Video</a>"
        else:
            if notification_type:
                print(f"  - Skipping notification: {notification_type}")
                reason = notification_type
            else:
                print("  - No notification needed")
                reason = "Not a live stream or already notified"

            processing_log.append(f"⏭️ Skipped: {reason}")

            debug_caption += f"<b>⏭️ NO NOTIFICATION</b>\n"
            debug_caption += f"Reason: {reason}\n\n"
            debug_caption += f"<a href='{video_data['video_url']}'>Watch Video</a>"

        # Send comprehensive debug notification with thumbnail
        thumbnail_url = f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg"
        telegram_debug.send_photo(thumbnail_url, debug_caption)

    except Exception as e:
        print(f"  ❌ Error processing video: {e}")
        import traceback
        traceback.print_exc()

    finally:
        if lock.locked():
            lock.release()

@app.route('/')
def home():
    """A simple homepage to show the server is running."""
    return "YouTube WebSub Server is running!"

@app.route('/webhook', methods=['GET', 'POST'], strict_slashes=False)
@require_google_ip  # Only allow requests from Google's IP ranges
@rate_limit(max_requests=100, window_seconds=60)  # Rate limiting
def webhook():
    """
    This endpoint handles both the verification GET request from the hub
    and the notification POST requests.
    """
    if request.method == 'GET':
        # --- Handle Subscription Verification ---
        print("\nReceived GET request from Hub for verification.")
        challenge_token = request.args.get('hub.challenge')
        if not challenge_token:
            print("  - Error: No challenge token found.")
            return "Error: Missing hub.challenge parameter.", 400

        print(f"  - Hub Mode: {request.args.get('hub.mode')}")
        print(f"  - Lease Seconds Granted: {request.args.get('hub.lease_seconds', 'Unknown')}")
        
        # Signal the background thread that verification was successful!
        verification_received.set()
        
        print("  - Responding with challenge token to verify.")
        return Response(challenge_token, mimetype='text/plain')

    elif request.method == 'POST':
        # --- Handle Incoming Notification ---
        print("\n---")
        print("Received POST request: A potential new video notification!")

        # 1. Verify the signature to ensure the request is from a trusted source
        signature_header = request.headers.get('X-Hub-Signature', '')
        if not verify_signature(signature_header, request.data):
            print("  - Error: Invalid signature. Ignoring request.")
            return "Error: Invalid signature.", 403

        print("  - Signature is valid!")
        
        # 2. Parse the XML notification data
        try:
            xml_root = ET.fromstring(request.data)
            ns = {
                'atom': 'http://www.w3.org/2005/Atom',
                'yt': 'http://www.youtube.com/xml/schemas/2015'
            }
            entry = xml_root.find('atom:entry', ns)

            if entry is not None:
                # Use our shared processing function
                raw_xml_string = request.data.decode('utf-8')
                process_single_entry(entry, raw_xml_string)
            else:
                 # This can happen if a video is deleted. The feed is updated but has no <entry>.
                print("  - Notification received, but it might be a deletion (no <entry> tag found).")

        except ET.ParseError as e:
            print(f"  - Error: Failed to parse XML. {e}")
            return "Error: Could not parse XML data.", 400

        print("---\n")
        return "Notification received.", 200

    else:
        return "Method not allowed", 405

def verify_signature(signature_header, data):
    """
    Verifies the HMAC signature of the incoming request.
    The signature is a SHA1 HMAC of the request body, using our secret key.
    """
    if not signature_header:
        return False
    try:
        method, signature = signature_header.split('=')
        if method.lower() != 'sha1':
            return False

        expected_signature = hmac.new(
            SECRET_KEY.encode('utf-8'),
            data,
            hashlib.sha1
        ).hexdigest()

        return hmac.compare_digest(signature, expected_signature)
    except (ValueError, IndexError):
        return False


def send_subscription_request(mode="subscribe"):
    """
    Sends a subscription (or unsubscription) request to the PubSubHubbub hub.
    This will persistently retry until successful and verified.
    """
    if not CALLBACK_URL_BASE:
        print("\n[ERROR] CALLBACK_URL_BASE is not set!")
        print("Please set the environment variable or edit the script.")
        print("Exiting subscription request.")
        return

    callback_full_url = f"{CALLBACK_URL_BASE.rstrip('/')}/webhook"
    print(f"\nAttempting to {mode}...")
    print(f"  - Hub URL: {HUB_URL}")
    print(f"  - Our Callback: {callback_full_url}")
    print(f"  - Topic: {TOPIC_URL}")

    success = False
    attempt = 1

    while not success:
        try:
            response = requests.post(HUB_URL, data={
                'hub.mode': mode,
                'hub.callback': callback_full_url,
                'hub.topic': TOPIC_URL,
                'hub.secret': SECRET_KEY,
                'hub.verify': 'async',
                'hub.lease_seconds': '864000' # Request maximum 10 days
            })
            
            if 200 <= response.status_code < 300:
                print(f"  - Attempt {attempt}: POST accepted! Waiting up to 5 mins for verification GET request...")
                
                # Clear any old events and wait for the webhook to receive the GET request
                verification_received.clear()
                is_verified = verification_received.wait(timeout=300)
                
                if is_verified:
                    print("  - Success! Subscription verified by hub.")
                    success = True
                else:
                    print("  - Attempt timeout: No verification received after 5 minutes. Retrying...")
                    attempt += 1
            elif response.status_code == 429:
                print(f"  - Attempt {attempt}: Rate limited (429). Waiting 60 seconds...")
                time.sleep(60)
                attempt += 1
            else:
                print(f"  - Attempt {attempt}: Error {response.status_code} - Retrying immediately...")
                attempt += 1
                
        except requests.exceptions.RequestException as e:
            print(f"  - Attempt {attempt}: Network error: {e}. Retrying immediately...")
            attempt += 1


def subscription_maintenance_loop():
    """
    Periodically resubscribes to the hub (Issue 4).
    Subscription lasts 7-10 days, so we resubscribe every 6 days.
    """
    while True:
        time.sleep(6 * 24 * 3600)
        print("\n--- Maintenance: Renewing YouTube PubSub Subscription ---")
        send_subscription_request("subscribe")
        # Lock cleanup kept empty to avoid race conditions as per original logic
        with video_locks_mutex:
            pass

def xml_polling_loop():
    """
    Polls the YouTube XML feed directly every 1 minute with verbose logging.
    Disguises as a browser to combat YouTube's fake 404 anti-bot outages.
    """
    print("\n[POLLER] Starting XML polling fallback thread (60s interval)...", flush=True)
    
    # We strictly use the standard feed. The /xml/ version is just a static WebSub stub!
    feed_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={YOUTUBE_CHANNEL_ID}"
    
    while True:
        try:
            # Disguise the request as a standard Windows Chrome browser to bypass bot blocks
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'en-GB,en;q=0.5'
            }
            
            print(f"\n[POLLER] Fetching feed: {feed_url}", flush=True)
            response = requests.get(feed_url, headers=headers, timeout=15)
            print(f"[POLLER] HTTP Status: {response.status_code}", flush=True)
            
            if response.status_code == 200:
                xml_root = ET.fromstring(response.content)
                ns = {
                    'atom': 'http://www.w3.org/2005/Atom',
                    'yt': 'http://www.youtube.com/xml/schemas/2015'
                }
                
                entries = xml_root.findall('atom:entry', ns)
                print(f"[POLLER] Found {len(entries)} videos in the XML feed.", flush=True)
                
                for entry in entries[:3]:
                    video_id_el = entry.find('yt:videoId', ns)
                    updated_el = entry.find('atom:updated', ns)
                    
                    if video_id_el is not None and updated_el is not None:
                        video_id = video_id_el.text
                        updated_time = updated_el.text
                        print(f"[POLLER] Checking video {video_id} (Updated: {updated_time})...", flush=True)
                        
                        if video_id not in poller_cache or poller_cache[video_id] != updated_time:
                            print(f"[POLLER] -> NEW or UPDATED! Triggering process_single_entry for {video_id}...", flush=True)
                            poller_cache[video_id] = updated_time
                            
                            raw_xml_string = response.content.decode('utf-8')
                            process_single_entry(entry, raw_xml_string)
                        else:
                            print(f"[POLLER] -> No changes for {video_id}, skipping.", flush=True)
                    else:
                        print("[POLLER] -> Warning: Malformed entry missing videoId or updated_time.", flush=True)
            else:
                print(f"[POLLER] YouTube returned {response.status_code}. (If 404, this is a known YouTube outage/anti-bot bug). Retrying in 60s.", flush=True)
                            
        except Exception as e:
            print(f"[POLLER] Exception during feed check: {e}", flush=True)
            
        time.sleep(60)            
        # Wait 60 seconds before checking again
        time.sleep(60)

if __name__ == '__main__':
    # Start initial subscription in a daemon thread so it doesn't block shutdown
    initial_sub_thread = threading.Timer(2.0, send_subscription_request, args=["subscribe"])
    initial_sub_thread.daemon = True
    initial_sub_thread.start()

    # Start maintenance loop in a daemon thread
    maintenance_thread = threading.Thread(target=subscription_maintenance_loop, daemon=True)
    maintenance_thread.start()
    
    # Start the XML polling fallback in a daemon thread
    polling_thread = threading.Thread(target=xml_polling_loop, daemon=True)
    polling_thread.start()

    print("Starting Flask server on port 5001...")
    app.run(host='0.0.0.0', port=5001, debug=True, use_reloader=False)
