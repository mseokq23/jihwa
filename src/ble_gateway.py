#!/usr/bin/env python3
"""
BLE Gateway for Jihwa

Flutter 앱과 BLE(GATT)를 통해 통신하여 다음 명령을 처리합니다.
- cmd=generate: Stable Diffusion 이미지 생성
- cmd=display: e-Paper로 이미지 표시
- cmd=status: 현재 상태 조회

UART 스타일 GATT 서비스(UUID: Nordic UART Profile)를 사용합니다.
  - RX(UUID ...002): 앱 -> 디바이스 (Write / Write Without Response)
  - TX(UUID ...003): 디바이스 -> 앱 (Notify / Read)

의존: bluezero (GATT Peripheral)
"""

import json
import os
import threading
import traceback
import subprocess
import time
from typing import Any, Dict, Optional

from bluezero import peripheral, adapter


# UUIDs (Nordic UART Service)
UART_SERVICE_UUID = '6E400001-B5A3-F393-E0A9-E50E24DCCA9E'
UART_RX_UUID = '6E400002-B5A3-F393-E0A9-E50E24DCCA9E'  # Write
UART_TX_UUID = '6E400003-B5A3-F393-E0A9-E50E24DCCA9E'  # Notify/Read


class BleGateway:
    """
    BLE UART 스타일 GATT 서버를 구동하고, 수신된 명령을 처리합니다.
    """

    def __init__(self, local_name: str = 'Jihwa') -> None:
        self._state_lock = threading.Lock()
        self._busy = False
        self._status: str = 'idle'
        self._message: str = ''
        self._latest_path: Optional[str] = None

        # 테마코드 -> 프롬프트 파일 매핑
        self._theme_to_prompt: Dict[str, str] = {
            'flowers': 'prompts/flowers.json',
            'ghibli': 'prompts/ghibli.json',
            'japanese': 'prompts/Japanese.json',
            'watercolor': 'prompts/landscape_watercolor.json',
            'medieval': 'prompts/Medieval.json',
            'tdkorean': 'prompts/tdkorean.json',
            'winter': 'prompts/winter.json',  # 신규 추가(존재하지 않으면 무시됨)
        }

        # 프로젝트 루트 기준으로 스크립트 경로 계산
        self._root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        self._image_dir = os.path.join(self._root_dir, 'image_dir')
        os.makedirs(self._image_dir, exist_ok=True)

        # 스타일/대상 분리 프롬프트 사전 로드(없으면 빈 dict)
        self._styles_path = os.path.join(self._root_dir, 'prompts', 'styles.json')
        self._subjects_path = os.path.join(self._root_dir, 'prompts', 'subjects.json')
        self._styles: Dict[str, str] = {}
        self._subjects: Dict[str, str] = {}
        try:
            if os.path.exists(self._styles_path):
                with open(self._styles_path, 'r', encoding='utf-8') as f:
                    raw = json.load(f)
                    self._styles = {str(k).lower(): str(v) for k, v in raw.items()}
            if os.path.exists(self._subjects_path):
                with open(self._subjects_path, 'r', encoding='utf-8') as f:
                    raw = json.load(f)
                    self._subjects = {str(k).lower(): str(v) for k, v in raw.items()}
        except Exception:
            # 로드 실패는 치명적이지 않음(기존 theme/prompt 경로 사용)
            pass

        # BLE 어댑터 및 Peripheral 초기화
        dongle = adapter.Adapter()  # 기본 어댑터
        self._ble = peripheral.Peripheral(
            adapter_addr=dongle.address,
            local_name=local_name,
        )

        # 서비스/캐릭터리스틱 구성
        self._ble.add_service(srv_id=1, uuid=UART_SERVICE_UUID, primary=True)
        # TX: Notify/Read (장치 -> 앱)
        self._ble.add_characteristic(
            srv_id=1,
            chr_id=1,
            uuid=UART_TX_UUID,
            value=[],
            notifying=False,
            flags=['notify', 'read'],
        )
        # RX: Write (앱 -> 장치)
        self._ble.add_characteristic(
            srv_id=1,
            chr_id=2,
            uuid=UART_RX_UUID,
            value=[],
            notifying=False,
            flags=['write-without-response', 'write'],
            write_callback=self._on_rx_write,
        )

    # ------------- BLE helpers -------------
    def _notify(self, payload: Dict[str, Any]) -> None:
        try:
            data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            tx_char = self._ble.get_characteristic(1, 1)
            tx_char.send_notify(data)
        except Exception:
            # Notify 실패는 치명적이지 않으므로 로깅만
            pass

    def _set_status(self, status: str, message: str = '', path: Optional[str] = None) -> None:
        self._status = status
        self._message = message
        self._latest_path = path
        self._notify({
            'status': status,
            'message': message,
            **({'path': path} if path else {}),
        })

    # ------------- Command handling -------------
    def _on_rx_write(self, value: bytearray, options: Dict[str, Any]) -> None:
        """
        앱에서 보낸 JSON 명령을 수신하는 콜백.
        긴 작업은 별도 스레드에서 처리합니다.
        """
        try:
            text = bytes(value).decode('utf-8').strip()
            cmd = json.loads(text)
        except Exception:
            self._set_status('error', 'invalid_json')
            return

        # 상태 조회는 즉시 처리
        if cmd.get('cmd') == 'status':
            self._notify({
                'status': self._status,
                'message': self._message,
                **({'path': self._latest_path} if self._latest_path else {}),
            })
            return

        # 카탈로그(사용 가능한 style/subject 키 목록)
        if cmd.get('cmd') == 'catalog':
            self._notify({
                'status': 'catalog',
                'styles': sorted(list(self._styles.keys())),
                'subjects': sorted(list(self._subjects.keys())),
            })
            return

        # generate/display는 배타 실행
        with self._state_lock:
            if self._busy:
                self._set_status('error', 'busy')
                return
            self._busy = True

        threading.Thread(target=self._dispatch_long_task, args=(cmd,), daemon=True).start()

    def _dispatch_long_task(self, cmd: Dict[str, Any]) -> None:
        try:
            name = cmd.get('cmd')
            if name == 'generate':
                self._handle_generate(cmd)
            elif name == 'display':
                self._handle_display(cmd)
            else:
                self._set_status('error', 'unknown_cmd')
        except Exception:
            self._set_status('error', 'exception')
        finally:
            with self._state_lock:
                self._busy = False

    # ------------- Operations -------------
    def _handle_generate(self, cmd: Dict[str, Any]) -> None:
        self._set_status('generating', 'starting')

        # 인자 추출
        prompt: str = cmd.get('prompt', '')
        theme: str = cmd.get('theme', '')
        style_key: Optional[str] = (cmd.get('style') or None)
        subject_key: Optional[str] = (cmd.get('subject') or None)
        width: int = int(cmd.get('width', 480))
        height: int = int(cmd.get('height', 800))
        steps: int = int(cmd.get('steps', 3))
        seed: Optional[int] = cmd.get('seed')

        # 커맨드 구성
        script = os.path.join(self._root_dir, 'src', 'generate_picture.py')
        output_dir = os.path.join(self._root_dir, 'image_dir')

        args = ['python3', script, output_dir,
                '--width', str(width),
                '--height', str(height),
                '--steps', str(steps)]

        if seed is not None:
            args += ['--seed', str(int(seed))]

        # 우선순위: style+subject 조합 > prompt 직접지정 > theme 프롬프트 파일
        composed_prompt: Optional[str] = None
        if style_key or subject_key:
            composed_prompt = self._compose_prompt(style_key, subject_key)
            if composed_prompt is None:
                # 알 수 없는 key가 있으면 에러 반환
                if style_key and style_key.lower() not in self._styles:
                    self._set_status('error', 'unknown_style')
                    return
                if subject_key and subject_key.lower() not in self._subjects:
                    self._set_status('error', 'unknown_subject')
                    return
        if composed_prompt:
            args += ['--prompt', composed_prompt]
        elif prompt:
            args += ['--prompt', prompt]
        else:
            prompts_path = self._theme_to_prompt.get(theme.lower()) if isinstance(theme, str) else None
            if prompts_path:
                args += ['--prompts', prompts_path]

        try:
            # 실행
            proc = subprocess.run(args, cwd=self._root_dir, capture_output=True, text=True)
            if proc.returncode != 0:
                self._set_status('error', f'generate_failed: {proc.stderr.strip()[:200]}')
                return
        except Exception as e:
            self._set_status('error', f'generate_exception: {e}')
            return

        out_path = os.path.join(output_dir, 'output.png')
        if os.path.exists(out_path):
            self._set_status('done', 'generated', out_path)
        else:
            self._set_status('error', 'output_missing')

    def _compose_prompt(self, style_key: Optional[str], subject_key: Optional[str]) -> Optional[str]:
        """
        스타일/대상 키로부터 조합 프롬프트를 생성합니다.
        - 둘 다 있으면: "{subject}, {style}"
        - 하나만 있으면: 해당 구절만 반환
        - 둘 다 없으면: None
        알 수 없는 키가 포함되면 None을 반환합니다.
        """
        if not style_key and not subject_key:
            return None

        style_phrase: Optional[str] = None
        subject_phrase: Optional[str] = None

        if style_key:
            style_phrase = self._styles.get(style_key.lower())
            if style_phrase is None:
                return None
        if subject_key:
            subject_phrase = self._subjects.get(subject_key.lower())
            if subject_phrase is None:
                return None

        if style_phrase and subject_phrase:
            return f"{subject_phrase}, {style_phrase}"
        return style_phrase or subject_phrase

    def _handle_display(self, cmd: Dict[str, Any]) -> None:
        self._set_status('displaying', 'starting')

        image_path = cmd.get('path') or os.path.join(self._root_dir, 'image_dir', 'output.png')
        portrait = bool(cmd.get('portrait', False))
        epd = str(cmd.get('epd', 'epd7in3f'))
        simulate = bool(cmd.get('simulate', False))

        if not os.path.exists(image_path):
            self._set_status('error', 'image_not_found')
            return

        script = os.path.join(self._root_dir, 'src', 'display_picture.py')
        args = ['python3', script, image_path, '--epd', epd]
        if portrait:
            args.append('-p')
        if simulate:
            args.append('--simulate_display')

        try:
            proc = subprocess.run(args, cwd=self._root_dir, capture_output=True, text=True)
            if proc.returncode != 0:
                self._set_status('error', f'display_failed: {proc.stderr.strip()[:200]}')
                return
        except Exception as e:
            self._set_status('error', f'display_exception: {e}')
            return

        self._set_status('done', 'displayed', image_path)

    # ------------- Run -------------
    def run(self) -> None:
        # 최초 상태 브로드캐스트
        self._set_status('idle', 'ready')
        # 광고 및 GATT 게시 (블로킹)
        self._ble.publish()


def main() -> int:
    try:
        gateway = BleGateway(local_name='Jihwa')
        gateway.run()
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception:
        traceback.print_exc()
        return 1


if __name__ == '__main__':
    raise SystemExit(main())


