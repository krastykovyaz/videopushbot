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
        params['v'] = self.API_VERSION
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
            return {'success': True, 'video_id': video_id, 'url': video_url}

        except Exception as e:
            logging.error(f"❌ VK: {e}")
            return {'success': False, 'error': str(e)}

    def upload_short(self, video_path, title, description, owner_id=None):
        """Publishes a vertical short as a VK clip (shortVideo.create). If VK
        refuses the clip (method not available for the token, upload error), the
        same file goes up as a regular video so the short is not lost."""
        try:
            logging.info(f"VK: uploading clip '{title}'")
            params = {'file_size': os.path.getsize(video_path), 'description': description, 'wallpost': 0}
            if owner_id:
                params['group_id'] = abs(owner_id)
            info = self._api('shortVideo.create', params)
            # Names only, never values: the reply holds a one-time upload address.
            logging.info(f"VK clip: shortVideo.create answered with fields {sorted(info) if isinstance(info, dict) else type(info).__name__}")
            if not isinstance(info, dict) or not info.get('upload_url') or info.get('video_id') is None:
                raise Exception("shortVideo.create returned no upload_url/video_id")
            with open(video_path, 'rb') as f:
                resp = requests.post(info['upload_url'], files={'video_file': f}, timeout=self.UPLOAD_TIMEOUT)
            if resp.status_code != 200:
                raise Exception(f"clip upload failed: HTTP {resp.status_code}")
            body = (getattr(resp, "text", "") or "")[:200]
            logging.info(f"VK clip: upload answered {resp.status_code}: {body}")
            if '"error"' in body:
                raise Exception(f"clip upload refused: {body}")
            owner = info.get('owner_id') or (-abs(owner_id) if owner_id else '')
            url = f"https://vk.com/clip{owner}_{info['video_id']}"
            logging.info(f"✅ VK clip: {url}")
            return {'success': True, 'video_id': info['video_id'], 'url': url, 'kind': 'clip'}
        except Exception as e:
            logging.warning(f"VK clip upload failed ({str(e)[:150]}), uploading it as a regular video")
            result = self.upload_video(video_path, title, description, owner_id=owner_id)
            result['kind'] = 'video'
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
