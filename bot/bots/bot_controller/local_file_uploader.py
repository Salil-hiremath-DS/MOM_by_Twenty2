import logging
import os
import shutil
import threading
from pathlib import Path

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


class LocalFileUploader:
    """M.O.M: keep the recording on the host instead of S3. The finished file is moved into ATTENDEE_LOCAL_RECORDING_DIR/done
    (a bind mount on the data drive); M.O.M picks it up from there by bot id. Same interface as S3FileUploader."""

    def __init__(self, directory, filename):
        self.directory = os.path.join(directory, "done")
        self.filename = filename
        self._upload_thread = None

    def upload_file(self, file_path: str, callback=None):
        self._upload_thread = threading.Thread(target=self._upload_worker, args=(file_path, callback), daemon=True)
        self._upload_thread.start()

    def _upload_worker(self, file_path: str, callback=None):
        try:
            src = Path(file_path)
            if not src.exists():
                raise FileNotFoundError(f"File not found: {src}")
            os.makedirs(self.directory, exist_ok=True)
            dst = os.path.join(self.directory, self.filename)
            tmp = dst + ".part"
            try:
                os.replace(src, tmp)  # same filesystem: instant
            except OSError:
                shutil.copyfile(src, tmp)
                src.unlink()
            os.chmod(tmp, 0o660)
            os.replace(tmp, dst)  # M.O.M only ever sees complete files
            logger.info(f"Moved recording {file_path} to {dst}")
            if callback:
                callback(True)
        except Exception as e:
            logger.error(f"Local recording move error: {e}")
            if callback:
                callback(False)

    def wait_for_upload(self):
        if self._upload_thread and self._upload_thread.is_alive():
            self._upload_thread.join()

    def delete_file(self, file_path: str):
        file_path = Path(file_path)
        if file_path.exists():
            file_path.unlink()
