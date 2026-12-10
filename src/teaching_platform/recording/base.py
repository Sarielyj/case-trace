from __future__ import annotations

from enum import StrEnum


class RecordingState(StrEnum):
    PREPARED = "prepared"
    STARTING = "starting"
    RECORDING = "recording"
    STOPPING = "stopping"
    FINALIZED = "finalized"
    FAILED = "failed"
    ABORTED = "aborted"


class RecordingSession:
    def __init__(self, recording_id: str) -> None:
        self.recording_id = recording_id
        self.state = RecordingState.PREPARED
        self.first_frame_confirmed = False
        self.capture_valid = False
        self.artifact_id: str | None = None
        self.frame_count: int | None = None
        self.duration_ms: int | None = None
        self.error: str | None = None

    def starting(self) -> None:
        self._require(RecordingState.PREPARED)
        self.state = RecordingState.STARTING

    def started(self) -> None:
        """兼容旧调用；外部进程应使用 starting() 等待首帧确认。"""
        self.starting()
        self.state = RecordingState.RECORDING

    def first_frame(self) -> None:
        if self.state not in {RecordingState.STARTING, RecordingState.RECORDING}:
            raise ValueError(f"当前录制状态不能确认首帧：{self.state.value}")
        self.state = RecordingState.RECORDING
        self.first_frame_confirmed = True
        self.capture_valid = True

    def stopping(self) -> None:
        self._require(RecordingState.RECORDING)
        self.state = RecordingState.STOPPING

    def finalized(self, *, artifact_id: str, frame_count: int, duration_ms: int) -> None:
        self._require(RecordingState.STOPPING)
        if not self.first_frame_confirmed or not self.capture_valid:
            raise ValueError("首帧与采集状态未确认，不能完成录制")
        if not artifact_id or frame_count < 1 or duration_ms < 1:
            raise ValueError("录制产物缺少有效媒体元数据")
        self.state = RecordingState.FINALIZED
        self.artifact_id = artifact_id
        self.frame_count = frame_count
        self.duration_ms = duration_ms

    def failed(self, reason: str) -> None:
        if self.state not in {RecordingState.STARTING, RecordingState.RECORDING, RecordingState.STOPPING}:
            raise ValueError(f"当前录制状态不能标记失败：{self.state.value}")
        self.state = RecordingState.FAILED
        self.capture_valid = False
        self.error = reason

    def aborted(self, reason: str) -> None:
        if self.state is RecordingState.ABORTED:
            return
        if self.state in {RecordingState.FINALIZED, RecordingState.FAILED, RecordingState.ABORTED}:
            raise ValueError(f"当前录制状态不能异常终止：{self.state.value}")
        self.state = RecordingState.ABORTED
        self.capture_valid = False
        self.error = reason

    @property
    def publishable(self) -> bool:
        return (
            self.state is RecordingState.FINALIZED
            and self.first_frame_confirmed
            and self.capture_valid
            and self.artifact_id is not None
            and self.frame_count is not None
            and self.duration_ms is not None
        )

    def _require(self, expected: RecordingState) -> None:
        if self.state is not expected:
            raise ValueError(f"录制状态 {self.state.value} 不允许此操作")
