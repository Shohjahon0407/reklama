"""Every CSS selector for t.me/s/<channel> pages lives here.

Verified on live pages on 2026-12-01 (kunuz, daryo, spotuz, uzreport, korzinkauz, uzumbank,
durov, pythonuz, mohirdev). When Telegram changes its markup, update this file and re-save the
fixtures in tests/fixtures/.
"""

# --- channel page (t.me/s/<username>) ---
CHANNEL_TITLE = ".tgme_channel_info_header_title"
CHANNEL_USERNAME = ".tgme_channel_info_header_username a"
CHANNEL_DESCRIPTION = ".tgme_channel_info_description"
CHANNEL_COUNTER = ".tgme_channel_info_counter"
COUNTER_VALUE = ".counter_value"
COUNTER_TYPE = ".counter_type"
# "Load older" link; data-before is the id to pass as ?before=. A ?before= page may also carry a
# data-after link for newer posts, so the attribute is part of the selector.
MORE_BEFORE = ".js-messages_more[data-before]"

# --- one post ---
MESSAGE = ".tgme_widget_message[data-post]"
SERVICE_MESSAGE_CLASS = "service_message"

# Replies quote the parent post with its own .tgme_widget_message_text (js-message_reply_text),
# so the post body must be matched by the js-message_text class, not the generic one.
TEXT = ".tgme_widget_message_text.js-message_text"
REPLY = ".tgme_widget_message_reply"
REPLY_AUTHOR = ".tgme_widget_message_author_name"
REPLY_TEXT = ".tgme_widget_message_text"

DATE_TIME = ".tgme_widget_message_date time[datetime]"
DATE_LINK = "a.tgme_widget_message_date"
VIEWS = ".tgme_widget_message_views"
META = ".tgme_widget_message_meta"
# Channel post signature; shown inside the meta line, before the "edited" label.
AUTHOR_SIGNATURE = ".tgme_widget_message_from_author"
FORWARDED_FROM_NAME = ".tgme_widget_message_forwarded_from_name"

LINK_PREVIEW = "a.tgme_widget_message_link_preview"
LINK_PREVIEW_SITE = ".link_preview_site_name"
LINK_PREVIEW_TITLE = ".link_preview_title"
LINK_PREVIEW_DESCRIPTION = ".link_preview_description"
LINK_PREVIEW_IMAGE = ".link_preview_image, .link_preview_right_image"

# Inline keyboard sits outside the bubble but still inside .tgme_widget_message.
INLINE_BUTTON = "a.tgme_widget_message_inline_button"
INLINE_BUTTON_TEXT = ".tgme_widget_message_inline_button_text"

POLL = ".tgme_widget_message_poll"
POLL_QUESTION = ".tgme_widget_message_poll_question"
POLL_TYPE = ".tgme_widget_message_poll_type"
POLL_OPTION = ".tgme_widget_message_poll_option"
POLL_OPTION_TEXT = ".tgme_widget_message_poll_option_text"
POLL_OPTION_PERCENT = ".tgme_widget_message_poll_option_percent"

# --- media; matched together so results come back in document order ---
PHOTO = "tgme_widget_message_photo_wrap"
VIDEO = "tgme_widget_message_video_player"
ROUND_VIDEO = "tgme_widget_message_roundvideo_player"
DOCUMENT = "tgme_widget_message_document_wrap"
VOICE = "tgme_widget_message_voice"
STICKER = "tgme_widget_message_sticker"
# Grouped albums are one block whose data-post is the first id; each member's media link is
# <channel>/<id>?single, which is how the other ids of the album are found.
MEDIA_ANY = ", ".join(
    f".{c}" for c in (PHOTO, VIDEO, ROUND_VIDEO, DOCUMENT, VOICE, STICKER)
)
VIDEO_SRC = "video[src]"
VIDEO_THUMB = ".tgme_widget_message_video_thumb, .tgme_widget_message_roundvideo_thumb"
VIDEO_WRAP = ".tgme_widget_message_video_wrap"
# The duration <time> has no datetime attribute; don't confuse it with the post date.
VIDEO_DURATION = ".message_video_duration, .tgme_widget_message_roundvideo_duration"
DOCUMENT_TITLE = ".tgme_widget_message_document_title"
DOCUMENT_EXTRA = ".tgme_widget_message_document_extra"
VOICE_DURATION = ".tgme_widget_message_voice_duration"
NOT_SUPPORTED_LABEL = ".message_media_not_supported_label"
# media_not_supported_cont is a hidden fallback for browsers that can't render the post; players
# carry their own "not supported in your browser" fallback even when the file is served.
NOT_SUPPORTED_SKIP_CONTAINERS = (
    "media_not_supported_cont",
    VIDEO,
    ROUND_VIDEO,
)

# Nodes whose content belongs to another post or another site, not to this post.
FOREIGN_CONTAINERS = ("tgme_widget_message_reply", "tgme_widget_message_link_preview")

# --- channel landing page (t.me/<username>); /s/ redirects here when the preview is off ---
INFO_TITLE = ".tgme_page_title"
INFO_EXTRA = ".tgme_page_extra"
INFO_ACTION = ".tgme_action_button_new"
