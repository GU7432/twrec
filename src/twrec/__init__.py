"""twrec — watch Twitch channels and Douyin rooms, record live streams, and upload them to the Internet Archive.

Live detection follows biliup's approach (batched Twitch GQL queries; Douyin room pages, see douyin.py).
Recording is delegated to streamlink (which has built-in Twitch ad filtering). Uploads go straight
to IA's S3-compatible API.
"""
