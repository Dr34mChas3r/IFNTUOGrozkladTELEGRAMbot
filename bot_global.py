import logging
import os
import re
import json
import hashlib
import asyncio
import traceback
import html
from datetime import datetime, timedelta, date, time
from typing import List, Dict, Optional
from enum import Enum
from io import BytesIO

import requests
import urllib3
from bs4 import BeautifulSoup, Tag
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, ChatMember
from telegram.constants import ChatType, ParseMode
from telegram.error import NetworkError, TimedOut, RetryAfter, Conflict
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes
from dotenv import load_dotenv
import pytz

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

try:
    from image_gen import ScheduleImageGenerator
except ImportError:
    print("⚠️ УВАГА: Файл image_gen.py не знайдено. Генерація картинок не працюватиме.")
    ScheduleImageGenerator = None

load_dotenv()

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv('BOT_TOKEN')
TIMEZONE = pytz.timezone('Europe/Kyiv')
DAILY_NOTIFICATION_TIME = time(7, 0, tzinfo=TIMEZONE)
WEEKLY_NOTIFICATION_TIME = time(17, 0, tzinfo=TIMEZONE)
WEEKLY_NOTIFICATION_DAY = 0
SCHEDULE_CHECK_INTERVAL = 30 * 60
MAX_PINNED_MESSAGES = 5

# Глобальне керування дебагом (за замовчуванням ВИМКНЕНО, щоб уникнути спаму помилками)
DEFAULT_GLOBAL_DEBUG = os.getenv('DEBUG_MODE', 'false').strip().lower() in ('1', 'true', 'yes', 'on')
_admin_id_raw = os.getenv('ADMIN_CHAT_ID', '').strip()
ADMIN_CHAT_ID: Optional[int] = int(_admin_id_raw) if _admin_id_raw.lstrip('-').isdigit() else None

# Вікно моніторингу лінків перед початком та після початку пари (у хвилинах)
REMINDER_LEAD_MINUTES = 5.5
REMINDER_POST_START_MINUTES = 15.0

PAIR_TIMES = {
    1: ("08:00", "09:20"),
    2: ("09:30", "10:50"),
    3: ("11:00", "12:20"),
    4: ("12:50", "14:10"),
    5: ("14:20", "15:40"),
    6: ("15:50", "17:10"),
    7: ("17:20", "18:40"),
    8: ("18:50", "20:10")
}

PAIR_EMOJIS = {
    1: "1️⃣", 2: "2️⃣", 3: "3️⃣", 4: "4️⃣",
    5: "5️⃣", 6: "6️⃣", 7: "7️⃣", 8: "8️⃣"
}

def get_pair_number(start_time) -> int:
    time_str = start_time.strftime("%H:%M")
    for pair_num, (start, end) in PAIR_TIMES.items():
        if time_str == start:
            return pair_num
    return 0

class ChangeType(Enum):
    ADDED = "added"
    REMOVED = "removed"
    MODIFIED = "modified"

class ScheduleEvent:
    def __init__(self, data: dict):
        self.raw_subject = data.get('subject', 'Невідомий предмет')
        self.teacher = data.get('teacher', '')
        self.room = data.get('room', '')
        self.event_type = data.get('type', '')
        self.group = data.get('group', '')
        self.is_remote = data.get('is_remote', False)
        self.links = data.get('links', [])
        self.start_time = data.get('start_time', datetime.now(TIMEZONE))
        self.end_time = data.get('end_time', datetime.now(TIMEZONE))
        self.is_cancelled = data.get('is_cancelled', False)
        
        self.is_elective = "*(в)" in self.raw_subject.lower() or "військова підготовка" in self.raw_subject.lower()
        self.is_unselected = False 

        self.subject = self._clean_subject(self.raw_subject)
        
        if not self.subject.strip():
            self.subject = self.raw_subject

        if self.is_cancelled:
            self.subject = f"[Увага! ЗАНЯТТЯ ВІДМІНЕНО!]{self.subject}"

        self.hash = self._calculate_hash()

    def _clean_subject(self, text: str) -> str:
        text = re.sub(r'(?i)Увага!\s*Заняття\s*відмінено!?\s*', '', text)
        text = re.sub(r'(?i)дистанційно', '', text)
        if self.event_type:
            escaped_type = re.escape(self.event_type)
            text = re.sub(fr'\({escaped_type}\)', '', text, flags=re.IGNORECASE)
        if self.teacher:
            text = text.replace(self.teacher, '')
        text = re.sub(r'\(підгр\.\s*\d+\)', '', text)
        text = re.sub(r'(доцент|професор|викладач|асистент|зав\.каф\.)\s+[A-ZА-ЯІЇЄ][a-zа-яіїє\']+\s+[A-ZА-ЯІЇЄ][a-zа-яіїє\']+(\s+[A-ZА-ЯІЇЄ][a-zа-яіїє\']+)?', '', text)
        text = re.sub(r'(доцент|професор|викладач|асистент|зав\.каф\.)\s+[A-ZА-ЯІЇЄ][a-zа-яіїє\']+\s+[A-ZА-ЯІЇЄ]\.([A-ZА-ЯІЇЄ]\.)?', '', text)
        text = re.sub(r'\d+[^\s]*\.ауд\.', '', text)
        text = text.replace('*', '').strip()
        text = re.sub(r'\s+', ' ', text)
        return text.strip()

    def _calculate_hash(self) -> str:
        links_str = ",".join(self.links)
        key_data = f"{self.start_time.isoformat()}-{self.subject}-{self.teacher}-{self.room}-{self.group}-{self.is_remote}-{links_str}"
        return hashlib.md5(key_data.encode()).hexdigest()[:8]

    def get_unique_key(self) -> str:
        return f"{self.start_time.strftime('%Y%m%d%H%M')}-{self.subject}-{self.group}"

    def to_dict(self) -> dict:
        return {
            'subject': self.raw_subject,
            'teacher': self.teacher,
            'room': self.room,
            'type': self.event_type,
            'group': self.group,
            'is_remote': self.is_remote,
            'links': self.links,
            'start_time': self.start_time.isoformat(),
            'end_time': self.end_time.isoformat(),
            'is_cancelled': self.is_cancelled
        }

    @classmethod
    def from_dict(cls, data: dict) -> 'ScheduleEvent':
        data['start_time'] = datetime.fromisoformat(data['start_time'])
        data['end_time'] = datetime.fromisoformat(data['end_time'])
        return cls(data)

    def matches_query(self, query: str) -> bool:
        q = query.lower()
        return (q in self.subject.lower() or
                q in self.teacher.lower() or
                q in self.room.lower() or
                q in self.event_type.lower() or
                q in self.group.lower())

class ScheduleChange:
    def __init__(self, change_type: ChangeType, event: ScheduleEvent, old_event: Optional[ScheduleEvent] = None):
        self.change_type = change_type
        self.event = event
        self.old_event = old_event

from storage_postgres import UserSettings, UserManager, build_schedule_cache_class
ScheduleCache = build_schedule_cache_class(ScheduleEvent, ChangeType, ScheduleChange, TIMEZONE)


class NungParser:
    API_URL = "https://dekanat.nung.edu.ua/cgi-bin/timetable_export.cgi"
    HTML_URL = "https://dekanat.nung.edu.ua/cgi-bin/timetable.cgi"
    _global_cache = {'teachers': [], 'rooms': [], 'timestamp': None}

    _URL_RE = re.compile(r'https?://[^\s<>"\']+')
    _TITLES_RE = re.compile(
        r'(?i)(зав\.\s*кафедрою|зав\.\s*каф\.|старший\s+викладач|ст\.\s*викл\.|доцент|професор|викладач|асистент)'
    )

    @staticmethod
    def _normalize(text):
        if not text:
            return ""
        text = text.lower().replace("–", "-").replace("—", "-").replace(" ", "").replace("`", "").replace("'", "").replace("'", "")
        trans_table = str.maketrans({'i': 'і', 'k': 'к', 'c': 'с', 'o': 'о', 'p': 'р',
                                    'x': 'х', 'a': 'а', 'e': 'е', 'h': 'н', 't': 'т', 'm': 'м', 'b': 'в'})
        return text.translate(trans_table)

    @staticmethod
    def _key(text: str) -> str:
        text = NungParser._normalize(text or "").replace('(в)', '')
        return re.sub(r'[^\w]', '', text)

    @staticmethod
    def _teacher_key(text: str) -> str:
        text = NungParser._TITLES_RE.sub('', text or '').replace('*', '').strip()
        tokens = text.split()
        return NungParser._key(tokens[0]) if tokens else ""

    @staticmethod
    def get_group_id(group_name: str) -> tuple[Optional[str], str]:
        params = {'req_type': 'obj_list', 'req_mode': 'group', 'show_ID': 'yes',
                  'req_format': 'json', 'coding_mode': 'WINDOWS-1251', 'bs': 'ok'}
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        }
        try:
            response = requests.get(NungParser.API_URL, params=params, headers=headers, timeout=10, verify=False)
            try:
                data = response.json()
            except:
                response = requests.get(NungParser.API_URL, params={
                                        **params, 'coding_mode': 'UTF-8'}, headers=headers, timeout=10, verify=False)
                data = response.json()

            if isinstance(data, dict) and 'code' in data and int(data['code']) < 0:
                err_msg = data.get('error_message', 'Сервер тимчасово не працює')
                logger.warning(f"Деканат віддав помилку: {err_msg}")
                return None, f"Відповідь деканату: {err_msg}"

            target = NungParser._normalize(group_name)
            root = data.get('psrozklad_export') or data.get('ps_rozklad_export')
            if root:
                for dept in root.get('departments', []):
                    for obj in dept.get('objects', []):
                        if NungParser._normalize(obj.get('name', '')) == target:
                            return obj.get('ID'), "OK"
            return None, "Таку групу не знайдено у списку деканату. Перевірте правильність написання."
        except Exception as e:
            logger.error(f"Group Search Error: {e}")
            return None, "Сервер деканату не відповідає (Timeout або помилка з'єднання)."

    @staticmethod
    def search_global(query: str) -> Dict:
        now = datetime.now()
        if not NungParser._global_cache['teachers'] or not NungParser._global_cache['timestamp'] or (now - NungParser._global_cache['timestamp']).seconds > 3600:
            try:
                t_data = NungParser._fetch_objects('teacher')
                r_data = NungParser._fetch_objects('room')
                if not t_data and not r_data:
                    return {"status": "error", "message": "Сервер деканату не надіслав дані (Timeout/Empty)"}
                NungParser._global_cache['teachers'] = t_data
                NungParser._global_cache['rooms'] = r_data
                NungParser._global_cache['timestamp'] = now
            except requests.exceptions.ConnectionError:
                return {"status": "error", "message": "Відсутній зв'язок з сервером dekanat.nung.edu.ua"}
            except Exception as e:
                return {"status": "error", "message": f"Непередбачена помилка: {str(e)}"}

        query_norm = NungParser._normalize(query)
        results = []
        for t in NungParser._global_cache['teachers']:
            if query_norm in NungParser._normalize(t.get('name', '')):
                results.append(
                    {'type_label': 'Викладач', 'type_code': 't', 'name': t['name'], 'id': t['ID']})
        for r in NungParser._global_cache['rooms']:
            if query_norm in NungParser._normalize(r.get('name', '')):
                results.append(
                    {'type_label': 'Аудиторія', 'type_code': 'r', 'name': r['name'], 'id': r['ID']})
        return {"status": "ok", "data": results[:20]}

    @staticmethod
    def _fetch_objects(req_mode: str) -> List[Dict]:
        for encoding in ['WINDOWS-1251', 'UTF-8']:
            params = {'req_type': 'obj_list', 'req_mode': req_mode, 'show_ID': 'yes',
                      'req_format': 'json', 'coding_mode': encoding, 'bs': 'ok'}
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
            }
            try:
                response = requests.get(NungParser.API_URL, params=params, headers=headers, timeout=15, verify=False)
                data = response.json()
                root = data.get('psrozklad_export') or data.get('ps_rozklad_export')
                if not root:
                    continue

                objects = []
                if req_mode == 'teacher':
                    for dept in root.get('departments', []):
                        objects.extend(dept.get('objects', []))
                elif req_mode == 'room':
                    for block in root.get('blocks', []):
                        objects.extend(block.get('objects', []))

                if objects:
                    return objects
            except Exception as e:
                logger.error(f"Fetch error ({encoding}): {e}")
        return []

    @staticmethod
    def _parse_cell_blocks(content_td) -> List[Dict]:
        blocks: List[Dict] = []
        current = None

        def new_block():
            b = {'subject': '', 'subgroup': None, 'teacher': '', 'urls': []}
            blocks.append(b)
            return b

        def add_url(block, url):
            url = url.strip().rstrip('.,;)')
            if url and url not in block['urls']:
                block['urls'].append(url)

        for el in content_td.descendants:
            if not isinstance(el, Tag):
                continue
            classes = el.get('class') or []

            if el.name == 'span' and 'p_name' in classes:
                current = new_block()
                current['subject'] = el.get_text(' ', strip=True)
            elif el.name == 'span' and 'gr2_name' in classes:
                m = re.search(r'підгр\.\s*(\d+)', el.get_text(' ', strip=True), re.IGNORECASE)
                if m and current is not None:
                    current['subgroup'] = m.group(1)
            elif el.name == 'span' and 't_name' in classes:
                if current is not None:
                    current['teacher'] = el.get_text(' ', strip=True)
            elif el.name == 'span' and 'comment' in classes:
                if current is None:
                    current = new_block()
                for url in NungParser._URL_RE.findall(el.get_text(' ', strip=True)):
                    add_url(current, url)
            elif el.name == 'a' and el.get('href'):
                href = el['href'].strip()
                if href.startswith(('http://', 'https://')):
                    if current is None:
                        current = new_block()
                    add_url(current, href)

        return blocks

    @staticmethod
    def _fetch_links_data(group_name: str, start_date: date, end_date: date) -> List[Dict]:
        links_data: List[Dict] = []
        if not group_name:
            return links_data

        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
            'Content-Type': 'application/x-www-form-urlencoded',
            'Referer': 'https://dekanat.nung.edu.ua/cgi-bin/timetable.cgi?n=700'
        }

        try:
            payload = {
                'n': '700', 'faculty': '0', 'teacher': '', 'course': '0',
                'group': group_name.encode('windows-1251', errors='replace'),
                'sdate': start_date.strftime('%d.%m.%Y'),
                'edate': end_date.strftime('%d.%m.%Y')
            }
            response = requests.post(NungParser.HTML_URL, data=payload, headers=headers, timeout=10, verify=False)
            response.encoding = 'windows-1251'
            soup = BeautifulSoup(response.text, 'html.parser')

            current_date = None
            for el in soup.find_all(['h4', 'tr']):
                if el.name == 'h4':
                    m = re.match(r'\s*(\d{2}\.\d{2}\.\d{4})', el.get_text(' ', strip=True))
                    if m:
                        current_date = m.group(1)
                    continue

                if not current_date:
                    continue

                tds = el.find_all('td', recursive=False)
                if len(tds) < 3:
                    continue

                time_match = re.search(r'(\d{2}:\d{2})', tds[1].get_text(' ', strip=True))
                if not time_match:
                    continue

                for block in NungParser._parse_cell_blocks(tds[2]):
                    block['date'] = current_date
                    block['time'] = time_match.group(1)
                    links_data.append(block)

        except Exception as e:
            logger.error(f"HTML Link Parsing Error: {e}")

        return links_data

    @staticmethod
    def _match_links(links_data: List[Dict], start_dt: datetime, subject_text: str,
                     teacher_name: str, subg_num: Optional[str]) -> List[str]:
        d = start_dt.strftime('%d.%m.%Y')
        t = start_dt.strftime('%H:%M')
        candidates = [b for b in links_data if b['date'] == d and b['time'] == t]
        if not candidates:
            return []

        subj_key = NungParser._key(subject_text)
        teacher_key = NungParser._teacher_key(teacher_name)

        scored = []
        for b in candidates:
            score = 0
            if b['subgroup'] and subg_num:
                if b['subgroup'] != subg_num:
                    continue
                score += 4
            b_subj = NungParser._key(b['subject'])
            if b_subj and subj_key and (b_subj in subj_key or subj_key in b_subj):
                score += 3
            b_teacher = NungParser._teacher_key(b['teacher'])
            if teacher_key and b_teacher and teacher_key == b_teacher:
                score += 2
            scored.append((score, b))

        if not scored:
            return []

        best = max(s for s, _ in scored)
        if best == 0 and len(scored) > 1:
            return []

        top = [b for s, b in scored if s == best]
        if len({tuple(b['urls']) for b in top}) > 1:
            return []

        return list(top[0]['urls'])

    @staticmethod
    def get_schedule(obj_id: str, start_date: date = None, end_date: date = None, obj_type: str = 'group', group_name: str = None) -> List[ScheduleEvent]:
        if not start_date:
            start_date = datetime.now(TIMEZONE).date() - timedelta(days=1)
        if not end_date:
            end_date = datetime.now(TIMEZONE).date() + timedelta(days=180)

        links_data = []
        if obj_type == 'group' and group_name:
            links_data = NungParser._fetch_links_data(group_name.lower(), start_date, end_date)

        return NungParser.get_schedule_json(obj_id, obj_type, start_date, end_date, links_data)

    @staticmethod
    def _split_merged_events(description: str) -> List[str]:
        subgroups = list(re.finditer(r'\(підгр\.\s*\d+\)', description))
        if len(subgroups) < 2:
            return [description]
        results = []
        prev_split = 0
        for i in range(len(subgroups)):
            match = subgroups[i]
            if i < len(subgroups) - 1:
                next_match = subgroups[i+1]
                search_start = match.end()
                search_end = next_match.start()
                segment = description[search_start:search_end]
                room_match = re.search(r'\d+[^\s]*\.ауд\.', segment)
                if room_match:
                    split_point = search_start + room_match.end()
                else:
                    teacher_match = re.search(r'[A-ZА-ЯІЇЄ]\.[A-ZА-ЯІЇЄ]\.', segment)
                    if teacher_match:
                        split_point = search_start + teacher_match.end()
                    else:
                        split_point = next_match.start()
                        last_caps = list(re.finditer(r'[A-ZА-ЯІЇЄ][a-zа-яіїє]+', segment))
                        if last_caps:
                            split_point = search_start + last_caps[-1].start()
            else:
                split_point = len(description)
            chunk = description[prev_split:split_point].strip()
            if chunk:
                results.append(chunk)
            prev_split = split_point
        return results
        
    @staticmethod
    def get_schedule_json(obj_id: str, obj_mode: str, start_date: date, end_date: date, links_data: List[Dict] = None) -> List[ScheduleEvent]:
        params = {
            'req_type': 'rozklad', 'req_mode': obj_mode, 'OBJ_ID': obj_id,
            'ros_text': 'separated', 'begin_date': start_date.strftime('%d.%m.%Y'),
            'end_date': end_date.strftime('%d.%m.%Y'), 'req_format': 'json', 'coding_mode': 'UTF8', 'bs': 'ok'
        }
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        }
        
        try:
            response = requests.get(NungParser.API_URL, params=params, headers=headers, timeout=10, verify=False)
            response.encoding = 'utf-8'
            data = response.json()
            
            if isinstance(data, dict) and 'code' in data:
                err_code = int(data['code'])
                if err_code < 0:
                    err_msg = data.get('error_message', 'Невідома помилка сервера')
                    logger.warning(f"API Деканату повернуло помилку {err_code}: {err_msg}")
                    raise Exception(f"Код {err_code}: {err_msg}")

            events = []
            root = data.get('psrozklad_export') or data.get('ps_rozklad_export')
            items = root.get('roz_items', []) if root else []

            for item in items:
                desc_raw = item.get('lesson_description')
                original_desc = str(desc_raw).strip() if desc_raw else ""

                if not original_desc:
                    title = item.get('title') or ""
                    teacher = item.get('teacher') or ""
                    room = item.get('room') or ""
                    reservation = item.get('reservation') or ""
                    parts = [str(title), str(teacher), str(room), str(reservation)]
                    original_desc = " ".join(p.strip() for p in parts if p.strip())

                descriptions = NungParser._split_merged_events(original_desc)
                json_link = item.get('link') or item.get('url') or ""
                has_multiple_subgroups = len(descriptions) > 1

                for description in descriptions:
                    date_str = item.get('date')
                    time_raw = item.get('lesson_time') or ""
                    time_range = time_raw.split('-')
                    
                    if len(time_range) != 2:
                        continue
                    try:
                        date_obj = datetime.strptime(date_str, '%d.%m.%Y').date()
                        start_time = datetime.strptime(time_range[0].strip(), '%H:%M').time()
                        end_time = datetime.strptime(time_range[1].strip(), '%H:%M').time()
                        start_dt = TIMEZONE.localize(datetime.combine(date_obj, start_time))
                        end_dt = TIMEZONE.localize(datetime.combine(date_obj, end_time))
                    except (ValueError, TypeError):
                        continue

                    room = item.get('room') or ""
                    if not room:
                        room_match = re.search(r'(\d+[^\s]*\.ауд\.)', description)
                        if room_match:
                            room = room_match.group(1)

                    event_type = item.get('type') or ""
                    if not event_type:
                        type_match = re.search(r'\((Л|Пр|Лаб|Л\+Пр|Sem|Екз|Конс)\)', description)
                        if type_match:
                            event_type = type_match.group(1)

                    clean_text = description.replace('*', '').strip()
                    teacher_name = item.get('teacher') or ""
                    base_group = item.get('object') or ""
                    subgroup_info = item.get('group') or ""

                    if obj_mode == 'group':
                        group_name = f"{base_group} {subgroup_info}".strip() if subgroup_info else base_group
                    else:
                        group_name = base_group
                        if not group_name:
                            gm = re.search(r'([A-ZА-ЯІЇЄ]{2,4}-\d{2}-\d)', clean_text)
                            if gm:
                                group_name = gm.group(0)
                        if subgroup_info:
                            group_name = f"{group_name} {subgroup_info}".strip()

                    if not teacher_name and obj_mode == 'group':
                        tm = re.search(r'(доцент|професор|викладач|асистент|зав\.каф\.)\s+[A-ZА-ЯІЇЄ][a-zа-яіїє\']+\s+[A-ZА-ЯІЇЄ][a-zа-яіїє\']+(\s+[A-ZА-ЯІЇЄ][a-zа-яіїє\']+)?', clean_text)
                        if tm:
                            teacher_name = tm.group(0)

                    is_remote = (item.get('online') in ['Tak', 'Yes', '1', 'Так', 'True']) or "дистанційно" in clean_text.lower()
                    clean_text = re.sub(r'(?i)дистанційно', '', clean_text).strip()
                    if not clean_text and item.get('title'):
                        clean_text = item.get('title')

                    is_cancelled = "відмінено" in str(item.get('replacement', '')).lower()
                    
                    subg_match = (re.search(r'підгр\.\s*(\d+)', group_name, re.IGNORECASE)
                                  or re.search(r'підгр\.\s*(\d+)', subgroup_info, re.IGNORECASE)
                                  or re.search(r'підгр\.\s*(\d+)', description, re.IGNORECASE))
                    subg_num = subg_match.group(1) if subg_match else None

                    final_links = []
                    if links_data:
                        final_links = NungParser._match_links(
                            links_data, start_dt,
                            subject_text=original_desc,
                            teacher_name=teacher_name,
                            subg_num=subg_num
                        )

                    if not final_links and json_link and not has_multiple_subgroups:
                        final_links.append(json_link)

                    is_elective_raw = "*(в)" in original_desc.lower() or "військова підготовка" in original_desc.lower()
                    subject_to_save = original_desc if is_elective_raw else (clean_text or original_desc)

                    event_data = {
                        'subject': subject_to_save, 
                        'type': event_type, 'teacher': teacher_name,
                        'room': room, 'group': group_name, 'is_remote': is_remote, 'links': final_links,
                        'start_time': start_dt, 'end_time': end_dt,
                        'is_cancelled': is_cancelled
                    }
                    events.append(ScheduleEvent(event_data))

            events.sort(key=lambda x: x.start_time)
            return events
        except Exception as e:
            logger.error(f"JSON Parse Error: {e}")
            return []

class ScheduleFormatter:
    @classmethod
    def _build_event_details(cls, event: ScheduleEvent, strikethrough: bool = False) -> str:
        lines = []
        subj_line = f"📚 {html.escape(event.subject)}"
        
        if event.is_unselected:
            subj_line = f"📓 [НЕ ОБРАНО] {html.escape(event.subject)}"
             
        if event.group:
            subj_line += f" {html.escape(event.group)}"
        if event.event_type:
            subj_line += f" ({html.escape(event.event_type)})"
            
        if strikethrough:
            lines.append(f"<s>{subj_line}</s>")
        else:
            if event.is_remote and not event.is_unselected:
                lines.append("💻🏡 <b>ДИСТАНЦІЙНО</b>")
            lines.append(subj_line)
            
            if not event.is_unselected:
                if event.teacher:
                    lines.append(f"👤🎓 {html.escape(event.teacher)}")
                if event.room:
                    lines.append(f"📍 {html.escape(event.room)}")
                if event.links:
                    for link in event.links:
                        safe_link = html.escape(link, quote=True)
                        link_lower = link.lower()
                        link_name = "Посилання на пару 🔗"
                        if "zoom" in link_lower:
                            link_name = "Zoom 🎥"
                        elif "meet.google" in link_lower:
                            link_name = "Google Meet 🎥"
                        elif "teams" in link_lower:
                            link_name = "Teams 🎥"
                        elif "dn.nung.edu.ua" in link_lower or "moodle" in link_lower:
                            link_name = "Moodle 📚"
                        lines.append(f'<a href="{safe_link}">{link_name}</a>')

        return "\n".join(lines)

    @classmethod
    def format_changes(cls, changes: List[ScheduleChange]) -> str:
        if not changes:
            return ""
        res = "🔄 <b>Зміни у розкладі:</b>\n\n"
        for c in changes:
            d_str = c.event.start_time.strftime('%d.%m')
            time_s = c.event.start_time.strftime('%H:%M')
            details = cls._build_event_details(c.event, strikethrough=(c.change_type == ChangeType.REMOVED))
            if c.change_type == ChangeType.ADDED:
                res += f"✅ <b>Додано ({d_str} | {time_s}):</b>\n{details}\n\n"
            elif c.change_type == ChangeType.REMOVED:
                res += f"❌ <b>Скасовано ({d_str} | {time_s}):</b>\n{details}\n\n"
            elif c.change_type == ChangeType.MODIFIED:
                res += f"✏️ <b>Змінено ({d_str} | {time_s}):</b>\n{details}\n\n"
        return res

    @classmethod
    def split_long_message(cls, text: str, max_length: int = 4000) -> List[str]:
        if len(text) <= max_length:
            return [text]
        parts = []
        while text:
            if len(text) <= max_length:
                parts.append(text)
                break
            split_pos = text.rfind('\n', 0, max_length)
            if split_pos == -1:
                split_pos = max_length
            parts.append(text[:split_pos])
            text = text[split_pos:].lstrip()
        return parts

class ScheduleBot:
    def __init__(self):
        self.formatter = ScheduleFormatter()
        self.user_manager = UserManager()
        self.cache_manager = ScheduleCache()
        self.image_generator = ScheduleImageGenerator(font_path="Roboto-Regular.ttf") if ScheduleImageGenerator else None
        self.application = None
        self._schedule_check_running = False
        self.global_debug: bool = DEFAULT_GLOBAL_DEBUG
        # Стан відправлених нагадувань та лінків за поточний день:
        # key: (chat_id, lesson_date, event_unique_key) -> {"reminder_sent": bool, "sent_links": set, "msg_id": Optional[int]}
        self._reminder_state: Dict[tuple, dict] = {}

    def can_manage_global_debug(self, chat_id: Optional[int]) -> bool:
        if chat_id is None or chat_id < 0:
            return False
        if ADMIN_CHAT_ID is not None:
            return chat_id == ADMIN_CHAT_ID
        return True

    def can_send_debug(self, chat_id: Optional[int] = None) -> bool:
        if not self.global_debug:
            return False
        if ADMIN_CHAT_ID is not None:
            return chat_id == ADMIN_CHAT_ID
        if chat_id is None or chat_id < 0:
            return False
        s = self.user_manager.get_user_settings(chat_id)
        return bool(getattr(s, 'debug_mode', False))

    def set_global_debug(self, enabled: bool):
        self.global_debug = enabled
        if not enabled:
            for uid, s in list(self.user_manager.users.items()):
                if getattr(s, 'debug_mode', False):
                    self.user_manager.update_user_setting(uid, 'debug_mode', False)

    @staticmethod
    def _subgroup_label(group: str) -> str:
        m = re.search(r'підгр\.\s*(\d+)', group or '', re.IGNORECASE)
        return f"підгр. {m.group(1)}" if m else ""

    @staticmethod
    def _link_label(link: str) -> str:
        l = link.lower()
        if 'zoom' in l:
            return "Zoom 🎥"
        if 'meet.google' in l:
            return "Meet 🎥"
        if 'teams' in l:
            return "Teams 🎥"
        if 'dn.nung.edu.ua' in l or 'moodle' in l:
            return "Moodle 📚"
        return "🔗"

    def _build_links_caption(self, events: List[ScheduleEvent], with_date: bool = False) -> str:
        entries: Dict[tuple, List[str]] = {}
        for e in events:
            if not e.links or e.is_unselected or e.is_cancelled:
                continue
            key = (e.start_time, e.subject, self._subgroup_label(e.group))
            bucket = entries.setdefault(key, [])
            for link in e.links:
                if link not in bucket:
                    bucket.append(link)

        lines = []
        for (start, subject, sg), links in sorted(entries.items(), key=lambda kv: (kv[0][0], kv[0][2])):
            emoji = PAIR_EMOJIS.get(get_pair_number(start), "📚")
            prefix = f"{start.strftime('%d.%m')} " if with_date else ""
            name = f"{subject} ({sg})" if sg else subject
            links_html = " | ".join(
                f'<a href="{html.escape(l, quote=True)}">{self._link_label(l)}</a>' for l in links
            )
            lines.append(f"{prefix}{emoji} {html.escape(name)}: {links_html}")
        return "\n".join(lines)

    @staticmethod
    def _fit_caption(caption: str, limit: int = 1024) -> str:
        def visible(t: str) -> int:
            return len(html.unescape(re.sub(r'<[^>]+>', '', t)))

        if visible(caption) <= limit:
            return caption
        lines = caption.split('\n')
        while lines and visible('\n'.join(lines)) > limit - 3:
            lines.pop()
        return '\n'.join(lines) + '\n…'

    def set_application(self, application):
        self.application = application
        self.application.bot_data['bot_instance'] = self
        self.application.job_queue.run_daily(self._daily_notification_job, time=DAILY_NOTIFICATION_TIME)
        self.application.job_queue.run_daily(self._weekly_notification_job, time=WEEKLY_NOTIFICATION_TIME, days=[WEEKLY_NOTIFICATION_DAY])
        self.application.job_queue.run_repeating(self._check_schedule_changes_job, interval=SCHEDULE_CHECK_INTERVAL, first=30)
        self.application.job_queue.run_repeating(self._class_reminder_job, interval=60, first=15)

    async def _is_user_admin(self, update: Update) -> bool:
        if not update.effective_chat or update.effective_chat.type == ChatType.PRIVATE:
            return True
        if not update.effective_user:
            return False
        try:
            member = await update.effective_chat.get_member(update.effective_user.id)
            return member.status in [ChatMember.OWNER, ChatMember.ADMINISTRATOR]
        except:
            return False

    async def _get_events(self, group_id: str, context: ContextTypes.DEFAULT_TYPE = None, chat_id: int = None, group_name: str = None, start_date: date = None, end_date: date = None) -> List[ScheduleEvent]:
        debug_info = ""
        try:
            events = await asyncio.to_thread(
                NungParser.get_schedule, 
                group_id, start_date=start_date, end_date=end_date, obj_type='group', group_name=group_name
            )
        except Exception as e:
            logger.error(f"Помилка отримання/парсингу: {e}")
            debug_info = f"❌ Деканат недоступний або повернув помилку:\n<code>{html.escape(str(e))}</code>"
            events = []
        
        if not events and not debug_info:
            debug_info = "❌ Деканат не повернув розклад (пуста відповідь)."

        if not events:
            logger.warning(f"Сервер не віддав розклад для {group_id}. Використовуємо локальний кеш.")
            cached_events = self.cache_manager._group_caches.get(group_id, [])
            if cached_events and start_date and end_date:
                events = [e for e in cached_events if start_date <= e.start_time.date() <= end_date]
            else:
                events = cached_events
            
            if events:
                debug_info += "\n✅ Розклад успішно піднято з локального кешу (Fallback)."
            else:
                debug_info += "\n⚠️ На жаль, у локальному кеші також немає даних на цей період."

        if context and chat_id and debug_info and ("❌" in debug_info or "⚠️" in debug_info):
            if self.can_send_debug(chat_id):
                try:
                    await context.bot.send_message(
                        chat_id=chat_id, 
                        text=f"🛠 <b>Системне повідомлення (Дебаг):</b>\n{debug_info}", 
                        parse_mode=ParseMode.HTML,
                        disable_notification=True
                    )
                except Exception as e:
                    logger.error(f"Не вдалося відправити дебаг у чат {chat_id}: {e}")

        return events

    def _apply_elective_filters(self, events: List[ScheduleEvent], chat_id: int):
        s = self.user_manager.get_user_settings(chat_id)
        disabled_list = getattr(s, 'disabled_electives', [])
        
        for e in events:
            if e.is_elective and e.subject in disabled_list:
                e.is_unselected = True

    async def _pin_message_with_management(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int):
        settings = self.user_manager.get_user_settings(chat_id)
        try:
            await context.bot.pin_chat_message(chat_id=chat_id, message_id=message_id, disable_notification=True)
            settings.pinned_messages.append(message_id)
            if len(settings.pinned_messages) > MAX_PINNED_MESSAGES:
                oldest_message_id = settings.pinned_messages.pop(0)
                try:
                    await context.bot.unpin_chat_message(chat_id=chat_id, message_id=oldest_message_id)
                except Exception as e:
                    logger.warning(f"Unpin error: {e}")
            self.user_manager.update_user_setting(chat_id, 'pinned_messages', settings.pinned_messages)
        except Exception as e:
            logger.error(f"Pin error: {e}")

    async def _weekly_notification_job(self, context: ContextTypes.DEFAULT_TYPE):
        users = [uid for uid, s in self.user_manager.users.items() if s.weekly_notifications]
        tomorrow = datetime.now(TIMEZONE).date() + timedelta(days=1)
        for chat_id in users:
            s = self.user_manager.get_user_settings(chat_id)
            if not s.group_id:
                continue
            
            events = await self._get_events(s.group_id, context=context, chat_id=chat_id, group_name=s.group_name, start_date=tomorrow, end_date=tomorrow + timedelta(days=6))
            if not events:
                continue
                
            self._apply_elective_filters(events, chat_id)
            
            if self.image_generator:
                photo_bio = self.image_generator.create_week_image(events, tomorrow, theme=getattr(s, 'theme', 'light'))
                try:
                    msg = await context.bot.send_photo(chat_id=chat_id, photo=photo_bio, caption=f"📅 Тиждень: {s.group_name}")
                    await self._pin_message_with_management(context, chat_id, msg.message_id)
                except Exception as e:
                    logger.error(f"Weekly error: {e}")

    async def _daily_notification_job(self, context: ContextTypes.DEFAULT_TYPE):
        today = datetime.now(TIMEZONE).date()
        users = [uid for uid, s in self.user_manager.users.items() if s.daily_notifications]
        for chat_id in users:
            s = self.user_manager.get_user_settings(chat_id)
            if not s.group_id:
                continue

            events = await self._get_events(s.group_id, context=context, chat_id=chat_id, group_name=s.group_name, start_date=today, end_date=today)
            if not events:
                continue

            self._apply_elective_filters(events, chat_id)

            if self.image_generator:
                photo_bio = self.image_generator.create_day_image(events, today, theme=getattr(s, 'theme', 'light'))

                caption = f"📅 Сьогодні: {s.group_name}"
                links_block = self._build_links_caption(events)
                if links_block:
                    caption += "\n\n🔗 <b>Посилання на пари:</b>\n" + links_block
                caption = self._fit_caption(caption)

                try:
                    msg = await context.bot.send_photo(chat_id=chat_id, photo=photo_bio, caption=caption, parse_mode=ParseMode.HTML)
                    await self._pin_message_with_management(context, chat_id, msg.message_id)
                except Exception as e:
                    logger.error(f"Daily error: {e}")

    async def _check_schedule_changes_job(self, context: ContextTypes.DEFAULT_TYPE):
        if self._schedule_check_running:
            return
        self._schedule_check_running = True
        try:
            active_groups = {}
            for s in self.user_manager.users.values():
                if s.group_id and s.change_notifications:
                    active_groups[s.group_id] = s.group_name

            for group_id, group_name in active_groups.items():
                new_events = await self._get_events(group_id, group_name=group_name)

                if not new_events:
                    old_events = self.cache_manager._group_caches.get(group_id, [])
                    if old_events:
                        continue

                changes = self.cache_manager.update_and_detect_changes(group_id, new_events)
                if changes:
                    text_changes = self.formatter.format_changes(changes)
                    if not text_changes.strip():
                        continue
                    targets = [uid for uid, s in self.user_manager.users.items() if s.group_id == group_id and s.change_notifications]
                    for chat_id in targets:
                        try:
                            msg = await context.bot.send_message(chat_id=chat_id, text=text_changes, parse_mode=ParseMode.HTML, disable_notification=True)
                            await self._pin_message_with_management(context, chat_id, msg.message_id)
                        except:
                            pass
        except Exception as e:
            logger.error(f"Check job error: {e}")
        finally:
            self._schedule_check_running = False

    def _is_within_pair_window(self, now: datetime) -> bool:
        today = now.date()
        for start_str, _ in PAIR_TIMES.values():
            h, m = map(int, start_str.split(":"))
            pair_start = TIMEZONE.localize(datetime.combine(today, time(h, m)))
            delta_min = (pair_start - now).total_seconds() / 60.0
            if -REMINDER_POST_START_MINUTES <= delta_min <= REMINDER_LEAD_MINUTES:
                return True

        for cached_events in self.cache_manager._group_caches.values():
            for e in cached_events:
                if e.start_time.date() == today:
                    delta_min = (e.start_time - now).total_seconds() / 60.0
                    if -REMINDER_POST_START_MINUTES <= delta_min <= REMINDER_LEAD_MINUTES:
                        return True
        return False

    async def _class_reminder_job(self, context: ContextTypes.DEFAULT_TYPE):
        now = datetime.now(TIMEZONE)
        today = now.date()

        # Очищаємо застарілий стан нагадувань за попередні дні
        stale_keys = [k for k in self._reminder_state if k[1] < today]
        for k in stale_keys:
            del self._reminder_state[k]

        # За межами вікна [-15 хв; +5.5 хв] від старту пар не навантажуємо сервер деканату
        if not self._is_within_pair_window(now):
            return

        # Зберігаємо і group_id, і реальний group_name (без нього HTML-парсер лінків не працює)
        groups_to_remind: Dict[str, dict] = {}
        for chat_id, s in self.user_manager.users.items():
            # Нагадування працюють ТІЛЬКИ в приватних повідомленнях (chat_id > 0)
            if chat_id > 0 and getattr(s, 'class_reminders', True) and s.group_id:
                entry = groups_to_remind.setdefault(s.group_id, {'group_name': s.group_name, 'chat_ids': []})
                if not entry['group_name'] and s.group_name:
                    entry['group_name'] = s.group_name
                entry['chat_ids'].append(chat_id)

        for group_id, info in groups_to_remind.items():
            group_name = info['group_name']
            chat_ids = info['chat_ids']

            try:
                # Витягуємо свіжий розклад і свіжі лінки з HTML-сторінки деканату на сьогодні
                events = await self._get_events(
                    group_id,
                    group_name=group_name,
                    start_date=today,
                    end_date=today
                )
                if not events:
                    continue

                for e in events:
                    delta_min = (e.start_time - now).total_seconds() / 60.0

                    # Активне вікно: за 5.5 хв до пари і до 15 хв після її початку
                    if not (-REMINDER_POST_START_MINUTES <= delta_min <= REMINDER_LEAD_MINUTES):
                        continue

                    is_general = (e.event_type in ['Л', 'Лекція', 'Л+Пр']) or ('загальноуніверситетськ' in e.subject.lower())
                    has_online_marker = e.is_remote or bool(e.links)

                    if not (has_online_marker and not e.is_cancelled and is_general):
                        continue

                    current_links = [l.strip() for l in (e.links or []) if l and l.strip()]
                    event_key = e.get_unique_key()

                    for chat_id in chat_ids:
                        s = self.user_manager.get_user_settings(chat_id)
                        disabled_list = getattr(s, 'disabled_electives', [])

                        # Якщо це вибіркова дисципліна і користувач її відключив — ігноруємо
                        if e.is_elective and e.subject in disabled_list:
                            continue

                        state_key = (chat_id, today, event_key)
                        state = self._reminder_state.setdefault(
                            state_key,
                            {'reminder_sent': False, 'sent_links': set(), 'msg_id': None}
                        )
                        new_links = [l for l in current_links if l not in state['sent_links']]

                        # ЕТАП 1: Основне нагадування за ~5 хв до пари (або щойно з'явився лінк після старту)
                        if not state['reminder_sent']:
                            if delta_min <= -2.0 and not new_links:
                                continue

                            header = (
                                "Через 5 хвилин почнеться дистанційна пара:"
                                if delta_min > 0
                                else "Дистанційна пара вже розпочалася:"
                            )
                            text = (
                                f"🔔 <b>Нагадування!</b>\n\n"
                                f"{header}\n"
                                f"{self.formatter._build_event_details(e)}"
                            )
                            if not current_links:
                                text += "\n⏳ <i>Посилання ще не додано — надішлю, щойно викладач додасть його.</i>"

                            try:
                                msg = await context.bot.send_message(
                                    chat_id=chat_id,
                                    text=text,
                                    parse_mode=ParseMode.HTML,
                                    disable_web_page_preview=True
                                )
                                state['reminder_sent'] = True
                                state['sent_links'].update(current_links)
                                state['msg_id'] = msg.message_id
                            except Exception as err:
                                logger.error(f"Не вдалося відправити нагадування користувачу {chat_id}: {err}")

                        # ЕТАП 2: Нагадування вже було, але викладач додав або оновив лінк пізніше
                        elif new_links:
                            prefix = (
                                "🔗 <b>З'явилося посилання на пару!</b>"
                                if not state['sent_links']
                                else "🔄 <b>Оновилося посилання на пару!</b>"
                            )
                            text = (
                                f"{prefix}\n\n"
                                f"{self.formatter._build_event_details(e)}"
                            )
                            try:
                                try:
                                    await context.bot.send_message(
                                        chat_id=chat_id,
                                        text=text,
                                        parse_mode=ParseMode.HTML,
                                        disable_web_page_preview=True,
                                        reply_to_message_id=state['msg_id']
                                    )
                                except Exception:
                                    await context.bot.send_message(
                                        chat_id=chat_id,
                                        text=text,
                                        parse_mode=ParseMode.HTML,
                                        disable_web_page_preview=True
                                    )
                                state['sent_links'].update(current_links)
                            except Exception as err:
                                logger.error(f"Не вдалося дослати лінк користувачу {chat_id}: {err}")

            except Exception as ex:
                logger.error(f"Помилка під час відправки нагадувань для групи {group_id}: {ex}")

    async def start_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg_obj = update.effective_message
        if not msg_obj:
            return
        s = self.user_manager.get_user_settings(update.effective_chat.id)
        msg = "👋 Привіт!\n"
        if s.group_name:
            msg += f"✅ Група: <b>{html.escape(s.group_name)}</b>\n"
        else:
            msg += "⚠️ Напишіть: <code>/group Назва</code>\n"
        await msg_obj.reply_text(msg, parse_mode=ParseMode.HTML, reply_markup=self.get_main_keyboard(), disable_notification=True)

    async def group_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg_obj = update.effective_message
        if not msg_obj:
            return
        if not await self._is_user_admin(update):
            return await msg_obj.reply_text("⛔ Тільки адміністратори чату можуть змінювати групу.")
        if not context.args:
            return await msg_obj.reply_text("❌ Приклад: `/group КІ-24-1`", parse_mode=ParseMode.MARKDOWN)
            
        group_name = " ".join(context.args)
        group_id, error_message = NungParser.get_group_id(group_name)
        
        if group_id:
            self.user_manager.update_user_group(update.effective_chat.id, group_name.upper(), group_id)
            events = await self._get_events(group_id, context=context, chat_id=update.effective_chat.id, group_name=group_name.upper())
            self.cache_manager.update_and_detect_changes(group_id, events)
            await msg_obj.reply_text(f"✅ Збережено: <b>{html.escape(group_name.upper())}</b>", parse_mode=ParseMode.HTML, reply_markup=self.get_main_keyboard())
        else:
            await msg_obj.reply_text(f"❌ <b>Помилка:</b> {html.escape(error_message)}", parse_mode=ParseMode.HTML)

    async def debug_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg_obj = update.effective_message
        if not msg_obj or not update.effective_chat:
            return
        chat_id = update.effective_chat.id
        if not self.can_manage_global_debug(chat_id):
            return await msg_obj.reply_text("⛔ Керування дебагом доступне лише адміністратору в особистих повідомленнях.")

        arg = context.args[0].strip().lower() if context.args else ""
        if arg in ("off", "0", "false", "викл", "вимк"):
            self.set_global_debug(False)
            return await msg_obj.reply_text("🔇 <b>Глобальний дебаг повністю ВИМКНЕНО</b> для всіх чатів.", parse_mode=ParseMode.HTML)
        elif arg in ("on", "1", "true", "вкл", "увімк"):
            self.set_global_debug(True)
            self.user_manager.update_user_setting(chat_id, 'debug_mode', True)
            return await msg_obj.reply_text("🛠 <b>Глобальний дебаг УВІМКНЕНО</b> (сповіщення про помилки надходитимуть лише вам в особисті).", parse_mode=ParseMode.HTML)
        else:
            new_state = not self.global_debug
            self.set_global_debug(new_state)
            if new_state:
                self.user_manager.update_user_setting(chat_id, 'debug_mode', True)
                return await msg_obj.reply_text("🛠 <b>Глобальний дебаг УВІМКНЕНО</b> (лише в особисті повідомлення).", parse_mode=ParseMode.HTML)
            else:
                return await msg_obj.reply_text("🔇 <b>Глобальний дебаг повністю ВИМКНЕНО</b> для всіх чатів.", parse_mode=ParseMode.HTML)

    async def _send_schedule_image(self, update: Update, events: List[ScheduleEvent], date_obj: date, mode: str, caption: str):
        if not self.image_generator:
            text_response = caption + "\n\n"
            for e in events:
                text_response += self.formatter._build_event_details(e) + "\n\n"
            
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("◀️ Меню", callback_data="back")]
            ])
            
            if update.callback_query:
                try:
                    await update.callback_query.message.edit_text(text_response, parse_mode=ParseMode.HTML, disable_web_page_preview=True, reply_markup=kb)
                except Exception as e:
                    if "Message is not modified" not in str(e):
                        await update.effective_chat.send_message(text_response, parse_mode=ParseMode.HTML, disable_web_page_preview=True, reply_markup=kb)
            else:
                await update.effective_chat.send_message(text_response, parse_mode=ParseMode.HTML, disable_web_page_preview=True, reply_markup=kb)
            return

        s = self.user_manager.get_user_settings(update.effective_chat.id)
        current_theme = getattr(s, 'theme', 'light')

        if mode == 'week':
            bio = self.image_generator.create_week_image(events, date_obj, theme=current_theme)
        else:
            bio = self.image_generator.create_day_image(events, date_obj, theme=current_theme)

        full_caption = caption
        links_block = self._build_links_caption(events, with_date=(mode == 'week'))
        if links_block:
            full_caption += "\n\n🔗 <b>Посилання на пари:</b>\n" + links_block
        full_caption = self._fit_caption(full_caption)

        prev_date = (date_obj - timedelta(days=1)).strftime("%Y-%m-%d")
        next_date = (date_obj + timedelta(days=1)).strftime("%Y-%m-%d")
        if mode == 'week':
            prev_date = (date_obj - timedelta(days=7)).strftime("%Y-%m-%d")
            next_date = (date_obj + timedelta(days=7)).strftime("%Y-%m-%d")

        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⬅️", callback_data=f"sched|{mode}|{prev_date}"),
             InlineKeyboardButton("Сьогодні", callback_data=f"sched|{mode}|today"),
             InlineKeyboardButton("➡️", callback_data=f"sched|{mode}|{next_date}")],
            [InlineKeyboardButton("◀️ Меню", callback_data="back")]
        ])

        if update.callback_query:
            if update.callback_query.message.photo:
                media = InputMediaPhoto(media=bio, caption=full_caption, parse_mode=ParseMode.HTML)
                try:
                    await update.callback_query.edit_message_media(media=media, reply_markup=kb)
                except Exception as e:
                    logger.warning(f"Edit media warning: {e}")
            else:
                await update.callback_query.message.delete()
                await update.effective_chat.send_photo(photo=bio, caption=full_caption, reply_markup=kb, parse_mode=ParseMode.HTML, disable_notification=True)
        else:
            await update.effective_chat.send_photo(photo=bio, caption=full_caption, reply_markup=kb, parse_mode=ParseMode.HTML, disable_notification=True)
            
    async def _generic_schedule_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE, mode='today', target_date=None):
        msg_obj = update.effective_message
        if not msg_obj:
            return
        s = self.user_manager.get_user_settings(update.effective_chat.id)
        if not s.group_id:
            return await msg_obj.reply_text("⚠️ Оберіть групу: `/group Назва`")

        now = datetime.now(TIMEZONE).date()
        if not target_date:
            target_date = now if mode == 'today' else (now + timedelta(days=1))
            if mode == 'week':
                target_date = now

        if mode == 'week':
            target_date = target_date - timedelta(days=target_date.weekday())
            fetch_start = target_date
            fetch_end = target_date + timedelta(days=6)
        else:
            fetch_start = target_date
            fetch_end = target_date

        events = await self._get_events(s.group_id, context=context, chat_id=update.effective_chat.id, group_name=s.group_name, start_date=fetch_start, end_date=fetch_end)
        
        self._apply_elective_filters(events, update.effective_chat.id)

        if mode == 'week':
            filtered_events = [e for e in events if target_date <= e.start_time.date() <= target_date + timedelta(days=6)]
            caption = f"📅 Розклад: {s.group_name}"
        else:
            filtered_events = [e for e in events if e.start_time.date() == target_date]
            caption = f"📅 {target_date.strftime('%d.%m')} - {s.group_name}"

        await self._send_schedule_image(update, filtered_events, target_date, mode, caption)

    async def today_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await self._generic_schedule_command(update, context, 'today')

    async def tomorrow_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await self._generic_schedule_command(update, context, 'tomorrow')

    async def week_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await self._generic_schedule_command(update, context, 'week')

    async def date_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg_obj = update.effective_message
        if not msg_obj:
            return
        if not context.args:
            return await msg_obj.reply_text("📅 Формат: `/date 19.12`", parse_mode=ParseMode.MARKDOWN)
        try:
            day, month = map(int, context.args[0].split('.'))
            target_date = date(datetime.now(TIMEZONE).year, month, day)
        except ValueError:
            return await msg_obj.reply_text("❌ Невірний формат. Приклад: `/date 19.12`", parse_mode=ParseMode.MARKDOWN)

        await self._generic_schedule_command(update, context, 'date', target_date)

    async def electives_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg_obj = update.effective_message
        if not msg_obj:
            return
        s = self.user_manager.get_user_settings(update.effective_chat.id)
        if not s.group_id:
            msg = "⚠️ Спочатку оберіть групу: /group"
            return await msg_obj.reply_text(msg)

        now = datetime.now(TIMEZONE).date()
        events = await self._get_events(s.group_id, context=context, chat_id=update.effective_chat.id, group_name=s.group_name, start_date=now, end_date=now + timedelta(days=180))
        
        electives = set()
        for e in events:
            if e.is_elective:
                electives.add(e.subject)

        if not electives:
            msg = "📚 У вашій групі не знайдено предметів з *(в) на найближчий семестр."
            return await msg_obj.reply_text(msg)

        keyboard = []
        disabled_list = getattr(s, 'disabled_electives', [])
        
        for el in sorted(electives):
            el_hash = hashlib.md5(el.encode()).hexdigest()[:10]
            is_disabled = el in disabled_list
            status = "❌" if is_disabled else "✅"
            keyboard.append([InlineKeyboardButton(f"{status} {el}", callback_data=f"toggle_el|{el_hash}")])
            
        keyboard.append([InlineKeyboardButton("◀️ Головне меню", callback_data="back")])
        text = "⚙️ <b>Керування вибірковими:</b>\n<i>Натисніть на предмет, щоб увімкнути (✅) або вимкнути (❌) його відображення:</i>"
        if update.callback_query:
            try:
                await update.callback_query.edit_message_text(text=text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.HTML)
            except Exception:
                await update.callback_query.message.delete()
                await update.effective_chat.send_message(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.HTML, disable_notification=True)
        else:
            await msg_obj.reply_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.HTML)

    async def search_all_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg_obj = update.effective_message
        if not msg_obj:
            return
        if not context.args:
            return await msg_obj.reply_text("🔍 Приклад: `/search_all Коваль`", parse_mode=ParseMode.MARKDOWN)

        result = await asyncio.to_thread(NungParser.search_global, " ".join(context.args))

        if result.get("status") == "error":
            error_msg = f"❌ <b>Помилка пошуку</b>\n\n⚠️ Суть: <code>{html.escape(str(result['message']))}</code>\n\n<i>Спробуйте пізніше.</i>"
            return await msg_obj.reply_text(error_msg, parse_mode=ParseMode.HTML)

        results = result.get("data", [])
        if not results:
            return await msg_obj.reply_text("❌ Нічого не знайдено.")

        keyboard = []
        for res in results:
            callback_data = f"view_sched_img|{res['type_code']}|{res['id']}|today"
            type_icon = "👨‍🏫" if res['type_code'] == 't' else "🚪"
            btn_text = f"{type_icon} {res['name']}"
            keyboard.append([InlineKeyboardButton(btn_text, callback_data=callback_data)])

        keyboard.append([InlineKeyboardButton("❌ Скасувати", callback_data="delete_msg")])
        await msg_obj.reply_text(f"🔍 Знайдено {len(results)}:", reply_markup=InlineKeyboardMarkup(keyboard), disable_notification=True)

    async def search_local_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg_obj = update.effective_message
        if not msg_obj:
            return
        s = self.user_manager.get_user_settings(update.effective_chat.id)
        if not s.group_id:
            return await msg_obj.reply_text("⚠️ Оберіть групу.")
        if not context.args:
            return await msg_obj.reply_text("🔍 Приклад: `/search Математика`", parse_mode=ParseMode.MARKDOWN)

        query = " ".join(context.args)
        events = await self._get_events(s.group_id, context=context, chat_id=update.effective_chat.id, group_name=s.group_name)
        found = [e for e in events if e.matches_query(query) and e.start_time.date() >= datetime.now(TIMEZONE).date()]
        if not found:
            return await msg_obj.reply_text("📭 Нічого не знайдено.")

        text = f"🔍 Результати для '{html.escape(query)}':\n\n"
        for e in found[:10]:
            text += self.formatter._build_event_details(e) + f"\n📆 {e.start_time.strftime('%d.%m')} {e.start_time.strftime('%H:%M')}\n\n"
        for part in self.formatter.split_long_message(text):
            await msg_obj.reply_text(part, parse_mode=ParseMode.HTML, disable_web_page_preview=True, disable_notification=True)

    async def notifications_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg_obj = update.effective_message
        if not msg_obj:
            return
        chat_id = update.effective_chat.id
        s = self.user_manager.get_user_settings(chat_id)
        is_admin = await self._is_user_admin(update)

        kb_rows = []
        if is_admin:
            theme_icon = "☀️ Світла" if getattr(s, 'theme', 'light') == 'light' else "🌙 Темна"
            kb_rows.append([InlineKeyboardButton(f"Тема: {theme_icon}", callback_data="toggle_theme")])
            kb_rows.append([InlineKeyboardButton(f"Сповіщення про зміни {'✅' if s.change_notifications else '❌'}", callback_data="toggle_changes")])
            kb_rows.append([InlineKeyboardButton(f"Щоденно о {DAILY_NOTIFICATION_TIME} {'✅' if s.daily_notifications else '❌'}", callback_data="toggle_daily")])
            kb_rows.append([InlineKeyboardButton(f"Розклад на тиждень о {WEEKLY_NOTIFICATION_TIME} {'✅' if s.weekly_notifications else '❌'}", callback_data="toggle_weekly")])
            
            # Налаштування нагадування лише для приватних повідомлень
            if chat_id > 0:
                reminders_enabled = getattr(s, 'class_reminders', True)
                kb_rows.append([InlineKeyboardButton(f"Нагадування за 5 хв {'✅' if reminders_enabled else '❌'}", callback_data="toggle_reminders")])

            # Глобальне керування дебагом (тільки в приватних чатах і тільки для адміна)
            if self.can_manage_global_debug(chat_id):
                kb_rows.append([InlineKeyboardButton(f"Глобальний дебаг 🛠️ {'✅' if self.global_debug else '❌'}", callback_data="toggle_debug")])

        kb_rows.append([InlineKeyboardButton("◀️ Назад", callback_data="back")])
        text = f"⚙️ Група: <b>{html.escape(s.group_name or 'Не обрано')}</b>"
        if not is_admin and update.effective_chat.type != ChatType.PRIVATE:
            text += "\n🔒 <i>Налаштування доступні лише адміністраторам.</i>"

        if update.callback_query:
            try:
                await update.callback_query.edit_message_text(text=text, reply_markup=InlineKeyboardMarkup(kb_rows), parse_mode=ParseMode.HTML)
            except Exception:
                await update.callback_query.message.delete()
                await update.effective_chat.send_message(text, reply_markup=InlineKeyboardMarkup(kb_rows), parse_mode=ParseMode.HTML, disable_notification=True)
        else:
            await msg_obj.reply_text(text, reply_markup=InlineKeyboardMarkup(kb_rows), parse_mode=ParseMode.HTML)

    def get_main_keyboard(self):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("📅 Сьогодні", callback_data="today"), InlineKeyboardButton("📅 Завтра", callback_data="tomorrow")],
            [InlineKeyboardButton("📊 Тиждень", callback_data="week"), InlineKeyboardButton("📚 Вибіркові", callback_data="electives")],
            [InlineKeyboardButton("⚙️ Меню", callback_data="notifications")]
        ])

    async def button_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        data = query.data

        try:
            await query.answer()
        except:
            pass

        if data == "delete_msg":
            await query.message.delete()
        elif data == "back":
            if query.message.text:
                try:
                    await query.edit_message_text("🏠 Головне меню:", reply_markup=self.get_main_keyboard())
                except:
                    await query.message.delete()
                    await query.message.chat.send_message("🏠 Головне меню:", reply_markup=self.get_main_keyboard(), disable_notification=True)
            else:
                await query.message.delete()
                await query.message.chat.send_message("🏠 Головне меню:", reply_markup=self.get_main_keyboard(), disable_notification=True)

        elif data in ['today', 'tomorrow', 'week']:
            await self._generic_schedule_command(update, context, data)
        elif data == "notifications":
            await self.notifications_command(update, context)
        elif data == "electives":
            await self.electives_command(update, context)

        elif data.startswith("toggle_el|"):
            if not await self._is_user_admin(update):
                return await query.answer("⛔ Тільки адміністратори можуть змінювати налаштування!", show_alert=True)
                
            el_hash = data.split("|")[1]
            s = self.user_manager.get_user_settings(update.effective_chat.id)
            
            now = datetime.now(TIMEZONE).date()
            events = await self._get_events(s.group_id, context=context, chat_id=update.effective_chat.id, group_name=s.group_name, start_date=now, end_date=now + timedelta(days=180))
            target_subject = next((e.subject for e in events if e.is_elective and hashlib.md5(e.subject.encode()).hexdigest()[:10] == el_hash), None)
            
            if target_subject:
                disabled_list = getattr(s, 'disabled_electives', [])
                
                if target_subject in disabled_list:
                    disabled_list.remove(target_subject)
                else:
                    disabled_list.append(target_subject)
                
                self.user_manager.update_user_setting(update.effective_chat.id, 'disabled_electives', disabled_list)
                setattr(s, 'disabled_electives', disabled_list)
                
                await self.electives_command(update, context)

        elif data.startswith("toggle_"):
            if not await self._is_user_admin(update):
                return await query.answer("⛔ Тільки адміністратори можуть змінювати налаштування!", show_alert=True)
            
            if data == "toggle_theme":
                s = self.user_manager.get_user_settings(update.effective_chat.id)
                new_theme = "dark" if getattr(s, 'theme', 'light') == "light" else "light"
                self.user_manager.update_user_setting(update.effective_chat.id, 'theme', new_theme)
                await self.notifications_command(update, context)
                return

            if data == "toggle_debug":
                chat_id = update.effective_chat.id
                if not self.can_manage_global_debug(chat_id):
                    return await query.answer("⛔ Керування дебагом доступне лише адміну в особистих повідомленнях!", show_alert=True)
                new_debug_state = not self.global_debug
                self.set_global_debug(new_debug_state)
                if new_debug_state:
                    self.user_manager.update_user_setting(chat_id, 'debug_mode', True)
                await self.notifications_command(update, context)
                return

            if data == "toggle_changes":
                setting = "change_notifications"
            elif data == "toggle_daily":
                setting = "daily_notifications"
            elif data == "toggle_weekly":
                setting = "weekly_notifications"
            elif data == "toggle_reminders":
                if update.effective_chat.id < 0:
                    return await query.answer("Ця функція доступна лише в приватних повідомленнях!", show_alert=True)
                setting = "class_reminders"
            else:
                return

            if data == "toggle_reminders":
                curr = getattr(self.user_manager.get_user_settings(update.effective_chat.id), setting, True)
            else:
                curr = getattr(self.user_manager.get_user_settings(update.effective_chat.id), setting, False)

            self.user_manager.update_user_setting(update.effective_chat.id, setting, not curr)
            await self.notifications_command(update, context)

        elif data.startswith("sched|"):
            parts = data.split("|")
            mode, date_str = parts[1], parts[2]
            target_date = datetime.now(TIMEZONE).date() if date_str == "today" else datetime.strptime(date_str, "%Y-%m-%d").date()
            await self._generic_schedule_command(update, context, mode, target_date)

        elif data.startswith("view_sched_img|"):
            parts = data.split("|")
            type_code, obj_id, date_str = parts[1], parts[2], parts[3]
            target_date = datetime.now(TIMEZONE).date() if date_str == "today" else datetime.strptime(date_str, "%Y-%m-%d").date()
            obj_mode = 'teacher' if type_code == 't' else 'room'

            events = await asyncio.to_thread(NungParser.get_schedule, obj_id, start_date=target_date, end_date=target_date, obj_type=obj_mode)

            s = self.user_manager.get_user_settings(update.effective_chat.id)
            current_theme = getattr(s, 'theme', 'light')

            if self.image_generator:
                bio = self.image_generator.create_day_image(events, target_date, theme=current_theme)
                prev_date = (target_date - timedelta(days=1)).strftime("%Y-%m-%d")
                next_date = (target_date + timedelta(days=1)).strftime("%Y-%m-%d")

                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("⬅️", callback_data=f"view_sched_img|{type_code}|{obj_id}|{prev_date}"),
                     InlineKeyboardButton("Сьогодні", callback_data=f"view_sched_img|{type_code}|{obj_id}|today"),
                     InlineKeyboardButton("➡️", callback_data=f"view_sched_img|{type_code}|{obj_id}|{next_date}")],
                    [InlineKeyboardButton("❌ Закрити", callback_data="delete_msg")]
                ])

                if query.message.photo:
                    await query.edit_message_media(media=InputMediaPhoto(bio, caption=f"Розклад: {obj_id}"), reply_markup=kb)
                else:
                    await query.message.delete()
                    await query.message.chat.send_photo(photo=bio, caption=f"Розклад: {obj_id}", reply_markup=kb, disable_notification=True)
                    
async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    # Ігноруємо тимчасові мережеві збої / перезапуски Heroku без спаму в чати
    if isinstance(context.error, (NetworkError, TimedOut, RetryAfter, Conflict)):
        logger.warning(f"Transient Telegram error: {context.error}")
        return

    logger.error("Exception while handling an update:", exc_info=context.error)

    if isinstance(update, Update) and update.callback_query:
        try:
            await update.callback_query.answer()
        except Exception:
            pass

    bot_instance: Optional[ScheduleBot] = context.bot_data.get('bot_instance')
    if not bot_instance or not bot_instance.global_debug:
        # Якщо глобальний дебаг вимкнено — взагалі нічого не надсилаємо в Telegram
        return

    chat_id = update.effective_chat.id if (isinstance(update, Update) and update.effective_chat) else None
    target_chat_id = ADMIN_CHAT_ID if ADMIN_CHAT_ID is not None else chat_id

    if not target_chat_id or not bot_instance.can_send_debug(target_chat_id):
        return

    tb_list = traceback.format_exception(None, context.error, context.error.__traceback__)
    tb_string = "".join(tb_list)
    source_info = f" (чат: <code>{chat_id}</code>)" if chat_id and chat_id != target_chat_id else ""
    error_msg = (
        f"🚨 <b>КРАШ БОТА!</b>{source_info} 🚨\n\n"
        f"<pre><code class='language-python'>{html.escape(tb_string[-3000:])}</code></pre>"
    )

    try:
        await context.bot.send_message(chat_id=target_chat_id, text=error_msg, parse_mode=ParseMode.HTML, disable_notification=True)
    except Exception as e:
        logger.error(f"Не зміг відправити помилку: {e}")

def main():
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN missing")
        return
    application = Application.builder().token(BOT_TOKEN).build()
    bot = ScheduleBot()
    bot.set_application(application)

    application.add_handler(CommandHandler("start", bot.start_command))
    application.add_handler(CommandHandler("group", bot.group_command))
    application.add_handler(CommandHandler("settings", bot.notifications_command))
    application.add_handler(CommandHandler("debug", bot.debug_command))
    application.add_handler(CommandHandler("search_all", bot.search_all_command))
    application.add_handler(CommandHandler("search", bot.search_local_command))
    application.add_handler(CommandHandler("date", bot.date_command))
    application.add_handler(CommandHandler("today", bot.today_command))
    application.add_handler(CommandHandler("tomorrow", bot.tomorrow_command))
    application.add_handler(CommandHandler("week", bot.week_command))
    application.add_handler(CommandHandler("electives", bot.electives_command))

    application.add_handler(CallbackQueryHandler(bot.button_callback))
    application.add_error_handler(global_error_handler)
    logger.info("Bot started...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == '__main__':
    main()
