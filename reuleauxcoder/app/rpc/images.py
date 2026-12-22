"""Bounded frontend-to-runtime image transfer, bound to a session generation."""

from __future__ import annotations

from reuleauxcoder.app.rpc.attachments import _SessionUploadBase
from reuleauxcoder.app.rpc.codec import decode, encode
from reuleauxcoder.domain.images import ImageReference
from reuleauxcoder.infrastructure.persistence.attachments import store_attachment
from reuleauxcoder.infrastructure.rpc.peer import RpcError


IMAGE_CHUNK_BYTES = 256 * 1024


class ImageUploads(_SessionUploadBase):
    _label = "Image"
    _chunk_bytes = IMAGE_CHUNK_BYTES

    def begin(self, session_id, session_generation, name, size_bytes):
        with self.server._lock:
            self._check_session(session_id, session_generation)
            limit = self.server.agent.image_store.config.import_max_bytes
            if (
                not isinstance(name, str)
                or len(name) > 256
                or type(size_bytes) is not int
                or not 0 < size_bytes <= limit
            ):
                raise RpcError(
                    -32602, f"Invalid image name or size (maximum {limit} bytes)"
                )
            return self._start_pending(
                session_id, session_generation, name, size_bytes
            )

    def preview(self, session_id, session_generation, image):
        """Read an imported input variant; never accept paths or original-cache reads."""
        with self.server._lock:
            self._check_session(session_id, session_generation)
            try:
                reference = decode(image)
                if (
                    not isinstance(reference, ImageReference)
                    or reference.size_bytes > 2 * 1024 * 1024
                ):
                    raise ValueError("Invalid image preview reference or size")
                store = self.server.agent.image_store
                store.validate_reference(session_id, reference)
                return store.data_url(session_id, reference)
            except (TypeError, ValueError, OSError) as error:
                raise RpcError(-32602, str(error)) from error

    def complete(self, upload_id):
        with self.server._lock:
            upload = self._upload(upload_id)
            if upload.received != upload.size:
                raise RpcError(-32602, "Image upload is incomplete")
            stored = None
            workspace = self._workspace()
            try:
                upload.file.seek(0)
                stored = store_attachment(
                    workspace,
                    upload.session_id,
                    upload.name,
                    upload.file,
                )
                upload.file.seek(0)
                image = self.server.agent.image_store.import_bytes(
                    upload.session_id,
                    upload.file.read(),
                    name=upload.name,
                    path=stored.path,
                )
                return encode(image)
            except (ValueError, OSError) as error:
                if stored is not None:
                    try:
                        stored_file = workspace / stored.path
                        stored_file.unlink(missing_ok=True)
                        stored_file.parent.rmdir()
                    except OSError:
                        pass
                raise RpcError(-32602, str(error)) from error
            finally:
                self.close()
