"""
Shared VK uploader — moved verbatim (no Telegram coupling to begin with) from
telegram_file_reciever_ru2.py.
"""

import logging
import os
import time

import requests


class VKUploader:
    API_URL = "https://api.vk.com/method"
    API_VERSION = "5.131"
    # Requests without a timeout can hang forever on a stalled connection —
    # since the pipeline's single worker blocks on this call, that freezes
    # the whole queue until the process is restarted.
    API_TIMEOUT = 30
    UPLOAD_TIMEOUT = 600

    def __init__(self, access_token):
        self.token = access_token
        logging.info("✅ VK API initialized")

    def _api(self, method, params):
        params['access_token'] = self.token
        params.setdefault('v', self.API_VERSION)
        resp = requests.post(f"{self.API_URL}/{method}", data=params, timeout=self.API_TIMEOUT).json()
        if 'error' in resp:
            raise Exception(f"VK API error {resp['error']['error_code']}: {resp['error']['error_msg']}")
        return resp['response']

    def upload_video(self, video_path, title, description, owner_id=None, thumbnail_path=None):
        try:
            logging.info(f"VK: uploading '{title}'")

            params = {
                'name': title,
                'description': description,
                'is_private': 0,
                'wallpost': 0,
            }
            if owner_id:
                params['group_id'] = abs(owner_id)

            save_info = self._api('video.save', params)
            upload_url = save_info['upload_url']
            video_id = save_info['video_id']
            owner_id_result = save_info['owner_id']

            logging.info(f"VK: got upload URL, video_id={video_id}")

            with open(video_path, 'rb') as f:
                upload_resp = requests.post(upload_url, files={'video_file': f}, timeout=self.UPLOAD_TIMEOUT)

            if upload_resp.status_code != 200:
                raise Exception(f"Upload failed: HTTP {upload_resp.status_code}")

            logging.info("VK: file uploaded, waiting for processing...")
            time.sleep(5)

            # NOTE: this used to also call _upload_cover() here, overwriting the
            # community's cover photo with each video's thumbnail — every new
            # publish silently replaced whatever cover the community had set.
            # _upload_cover() is kept below for deliberate/manual use only.

            video_url = f"https://vk.com/video{owner_id_result}_{video_id}"
            logging.info(f"✅ VK: {video_url}")
            return {'success': True, 'video_id': video_id, 'owner_id': owner_id_result, 'url': video_url}

        except Exception as e:
            logging.error(f"❌ VK: {e}")
            return {'success': False, 'error': str(e)}

    def post_to_wall(self, group_owner_id, video_owner_id, video_id, message):
        """Posts an uploaded video on the wall of its group, as the group itself.
        group_owner_id is the negative group id; needs a token with the "wall" right of a group admin.
        Returns {'success', 'post_id', 'url'} or {'success': False, 'error'}."""
        params = {'owner_id': group_owner_id, 'from_group': 1, 'message': message[:16000],
                  'attachments': f"video{video_owner_id}_{video_id}"}
        for attempt in range(2):
            try:
                post_id = self._api('wall.post', dict(params))['post_id']
                url = f"https://vk.com/wall{group_owner_id}_{post_id}"
                logging.info(f"✅ VK wall: {url}")
                return {'success': True, 'post_id': post_id, 'url': url}
            except Exception as e:
                too_busy = any(f"error {code}:" in str(e) for code in (1, 6, 9, 10))   # try once more
                if attempt == 0 and too_busy:
                    time.sleep(3)
                    continue
                logging.error(f"❌ VK wall: {e}")
                return {'success': False, 'error': str(e)}

    # VK turns a vertical video of under a minute into a clip by itself (type "short_video"),
    # so a short is uploaded like any video. The clip API (shortVideo.create) is not offered
    # to the bot's token: "Unknown method" at every API version (checked 2026-11-08).
    CLIP_CHECKS = 3
    CLIP_CHECK_DELAY = 10

    def upload_short(self, video_path, title, description, owner_id=None):
        """Uploads a vertical short and reports what VK made of it:
        {'success', 'video_id', 'url', 'kind': 'clip' | 'video'}."""
        result = self.upload_video(video_path, title, description, owner_id=owner_id)
        result['kind'] = 'video'
        if not result.get('success'):
            return result
        owner, video_id = result.get('owner_id'), result.get('video_id')
        for attempt in range(self.CLIP_CHECKS):          # VK classifies the upload while it processes it
            try:
                items = self._api('video.get', {'videos': f"{owner}_{video_id}", 'v': '5.199'}).get('items') or []
                kind = items[0].get('type') if items else None
                logging.info(f"VK: uploaded short {owner}_{video_id} is of type {kind!r}")
                if kind == 'short_video':
                    result['kind'] = 'clip'
                    result['url'] = f"https://vk.com/clip{owner}_{video_id}"
                    break
            except Exception as e:
                logging.warning(f"VK: could not check the type of {owner}_{video_id}: {str(e)[:120]}")
            if attempt < self.CLIP_CHECKS - 1:
                time.sleep(self.CLIP_CHECK_DELAY)
        return result

    def _upload_cover(self, group_id, image_path):
        upload_info = self._api('photos.getOwnerCoverPhotoUploadServer', {
            'group_id': group_id,
            'crop_x': 0, 'crop_y': 0,
            'crop_x2': 1590, 'crop_y2': 400
        })
        with open(image_path, 'rb') as f:
            resp = requests.post(upload_info['upload_url'], files={'photo': f}, timeout=self.UPLOAD_TIMEOUT).json()
        self._api('photos.saveOwnerCoverPhoto', {
            'hash': resp['hash'],
            'photo': resp['photo']
        })
        logging.info("✅ VK: cover uploaded")
