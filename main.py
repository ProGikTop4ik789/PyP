import asyncio
import json
import random
import socket
import struct
import threading
import time
import tkinter as tk
from tkinter import ttk
import datetime # Добавьте этот импорт в начало файла main.py
import zlib
import subprocess
import math

# Твои сетевые настройки
LOCAL_HOST = '0.0.0.0'
LOCAL_PORT = 25565

REMOTE_HOST = 'localhost' # Замените аддресс на нужный
REMOTE_PORT = 1234 # Замените порт на нужный

COMPRESSION_THRESHOLD = 256
active_clients = []
server_writer_global = None  # Ссылка на поток сервера для автономной отправки "колбасы"

# Переменные состояния
last_time_packet = 0.0
current_tps = 20.0
derp_mode_active = False  # Переключатель режима "Колбасы"
derp_angle = 0.0
is_player_on_ground = True  # Запоминаем статус OnGround, чтобы server не кикал за флай

# --- НАСТРОЙКИ ГОЛОДА, БЛИНКА И ЛИМБО ---
food_mode_active = False  # Флаг переключателя режима голода
blink_mode_active = False  # Флаг переключателя полной заморозки (Blink)
limbo_mode_active = False  # Флаг режима Лимбо
HEALTH_PACKET_ID = 0x57  # ID пакета Set Health для версии 1.20.1

COLOR_MAP = {
    "Золотой": "gold",
    "Красный": "red",
    "Сиреневый": "light_purple",
    "Зеленый": "green",
    "Голубой": "aqua",
    "Белый": "white",
    "Жёлтый": "yellow",
    "Серый": "gray",
    "Тёмно-серый": "dark_gray",
    "Синий": "blue",
    "Чёрный": "black"
}

def log_packet(direction, data):
    """Логирует данные пакета в консоль в читаемом виде."""
    try:
        # data[0] - ID пакета (если не сжат)
        # Просто выводим длину и начало байтов для примера
        hex_data = data.hex()[:100] + ("..." if len(data) > 50 else "")
        print(f"[LOG][{direction}] Length: {len(data)} | Data: {hex_data}")
    except Exception as e:
        print(f"[LOG ERROR] {e}")

def encode_varint(val):
    """Кодирование VarInt для протокола Minecraft"""
    total = b''
    if val == 0:
        return b'\x00'
    while val > 0:
        byte = val & 0x7F
        val >>= 7
        if val > 0:
            byte |= 0x80
        total += bytes([byte])
    return total

def decode_varint(data, index=0):
    """Декодирование VarInt из байтового массива"""
    result = 0
    shift = 0
    while True:
        if index >= len(data):
            return result, index
        byte = data[index]
        result |= (byte & 0x7F) << shift
        index += 1
        if not (byte & 0x80):
            break
        shift += 7
    return result, index

async def read_full_packet(reader):
    """Считывает из TCP-потока ровно один целый пакет Minecraft, предотвращая VarInt too big на прокси"""
    try:
        packet_len = 0
        shift = 0
        while True:
            byte_buf = await reader.read(1)
            if not byte_buf:
                return None
            b = byte_buf[0]
            packet_len |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 35:
                return None

        packet_data = b''
        while len(packet_data) < packet_len:
            chunk = await reader.read(packet_len - len(packet_data))
            if not chunk:
                return None
            packet_data += chunk
        
        return encode_varint(packet_len) + packet_data
    except Exception:
        return None

def fix_and_compress(packet_id, payload_bytes):
    """Правильный упаковщик пакетов с учетом сжатия Netty"""
    uncompressed_data = bytes([packet_id]) if isinstance(packet_id, int) else packet_id
    uncompressed_data += payload_bytes
    uncompressed_length = len(uncompressed_data)
    
    if uncompressed_length >= COMPRESSION_THRESHOLD:
        compressed_body = zlib.compress(uncompressed_data)
        uncompressed_len_varint = encode_varint(uncompressed_length)
        full_packet_payload = uncompressed_len_varint + compressed_body
    else:
        uncompressed_len_varint = b'\x00'
        full_packet_payload = uncompressed_len_varint + uncompressed_data
        
    full_packet_len_varint = encode_varint(len(full_packet_payload))
    return full_packet_len_varint + full_packet_payload

def make_minecraft_packet(text_str, mode, color_name, is_obfuscated=False):
    """Создает правильно упакованный текстовый пакет, исправленный под 1.20+"""
    mc_color = COLOR_MAP.get(color_name, "white")
    
    json_data = {
        "text": text_str,
        "color": mc_color,
        "bold": True,
        "italic": False,
        "obfuscated": is_obfuscated
    }
    json_bytes = json.dumps(json_data).encode('utf-8')
    string_len = encode_varint(len(json_bytes))

    if mode == "Чат (Chat)":
        packet_id = b'\x64'  # System Chat
        is_action_bar = b'\x00'  # False
        return fix_and_compress(packet_id, string_len + json_bytes + is_action_bar)
        
    elif mode == "Полоска над ХП (ActionBar)":
        packet_id = b'\x64'  # System Chat
        is_action_bar = b'\x01'  # True
        return fix_and_compress(packet_id, string_len + json_bytes + is_action_bar)
        
    elif mode == "Центр экрана (Title)":
        packet_id = b'\x5F'  # Set Title Text
        return fix_and_compress(packet_id, string_len + json_bytes)
    else:
        return b''

def make_fly_packet():
    """Создает чистый пакет Player Abilities для 1.20+ (ID 0x34)"""
    packet_id = b'\x34'
    flags = b'\x06'  # Разрешить полет + летит
    fly_speed = b'\x3D\x4C\xCC\xCD'   # 0.05
    walk_speed = b'\x3D\xCC\xCC\xCD'  # 0.1
    return fix_and_compress(packet_id, flags + fly_speed + walk_speed)

def make_health_food_packet():
    """Создает пакет Set Health (Макс ХП, Макс Голод)"""
    global HEALTH_PACKET_ID
    health_bytes = struct.pack('>f', 20.0)
    food_bytes = encode_varint(20)
    saturation_bytes = struct.pack('>f', 5.0)
    return fix_and_compress(HEALTH_PACKET_ID, health_bytes + food_bytes + saturation_bytes)

def send_limbo_teleport(client_writer):
    """
    Отправляет клиенту абсолютно точный пакет синхронизации позиции для 1.20.1 (ID 0x3E)
    с учетом структуры включенного сжатия (Compression Enabled).
    """
    packet_id = b'\x3E'
    
    # Считаем payload (ровно 34 байта)
    x = struct.pack('>d', 0.0)
    y = struct.pack('>d', 64.0)
    z = struct.pack('>d', 0.0)
    yaw = struct.pack('>f', 0.0)
    pitch = struct.pack('>f', 0.0)
    flags = b'\x00'                  # 1 байт
    teleport_id = encode_varint(1)    # 1 байт (VarInt для числа 1)
    
    uncompressed_body = packet_id + x + y + z + yaw + pitch + flags + teleport_id
    
    # Так как размер (35 байт) меньше COMPRESSION_THRESHOLD (256),
    # пакет для Netty со включенным сжатием должен выглядеть так:
    # [Длина всего пакета] -> [VarInt 0 (без сжатия)] -> [ID пакета] -> [Данные]
    
    data_length = b'\x00' # Сигнализирует, что пакет НЕ сжат Zlib
    packet_payload = data_length + uncompressed_body
    
    full_packet = encode_varint(len(packet_payload)) + packet_payload
    
    try:
        client_writer.write(full_packet)
    except Exception as e:
        print(f"[-] Ошибка отправки телепорта: {e}")

def send_unload_chunks_limbo(client_writer):
    """
    Безопасный метод очистки мира: шлет валидные пакеты Unload Chunk (ID 0x1E).
    Клиент мгновенно выгружает мир и видит чистую пустоту без крашей протокола.
    """
    packet_id = b'\x1E'  # Валидный ID пакета Unload Chunk в 1.20.1
    # Выгружаем область чанков вокруг игрока
    for cx in range(-12, 13):
        for cz in range(-12, 13):
            chunk_x = struct.pack('>i', cx)
            chunk_z = struct.pack('>i', cz)
            packet = fix_and_compress(packet_id, chunk_x + chunk_z)
            try:
                client_writer.write(packet)
            except:
                pass

async def food_loop_task():
    global food_mode_active, active_clients
    while True:
        try:
            if food_mode_active and active_clients:
                packet = make_health_food_packet()
                for client_writer in active_clients:
                    try:
                        client_writer.write(packet)
                        await client_writer.drain()
                    except Exception:
                        pass
        except Exception as e:
            print(f"[-] Ошибка в фоновом потоке голода: {e}")
        await asyncio.sleep(1.5)

async def derp_loop_task():
    global derp_mode_active, derp_angle, server_writer_global, is_player_on_ground
    while True:
        try:
            if derp_mode_active and server_writer_global:
                derp_angle = (derp_angle + 50.0) % 360.0
                fake_yaw_bytes = struct.pack('>f', derp_angle)
                fake_pitch_bytes = struct.pack('>f', random.choice([-90.0, 45.0, 90.0]))
                on_ground_byte = b'\x01' if is_player_on_ground else b'\x00'
                
                new_payload = fake_yaw_bytes + fake_pitch_bytes + on_ground_byte
                modified_packet = fix_and_compress(b'\x16', new_payload)
                
                server_writer_global.write(modified_packet)
                await server_writer_global.drain()
        except Exception as e:
            print(f"[-] Ошибка в фоновом цикле Derp: {e}")
        await asyncio.sleep(0.05)

async def pipe_server_to_client(reader, writer):
    """Поток от Сервера к Игроку."""
    global last_time_packet, current_tps, food_mode_active, HEALTH_PACKET_ID, limbo_mode_active
    try:
        while True:
            data = await read_full_packet(reader)
            if not data:
                break
            
            now = time.time()
            if last_time_packet != 0.0:
                delta = now - last_time_packet
                if 0.5 <= delta <= 5.0:
                    calculated_tps = 20.0 / delta
                    current_tps = (current_tps * 0.7) + (min(20.0, max(0.0, calculated_tps)) * 0.3)
            last_time_packet = now

            try:
                idx = 0
                pkt_len, idx = decode_varint(data, idx)
                comp_len, idx = decode_varint(data, idx)
                
                if comp_len == 0 and idx < len(data):
                    packet_id = data[idx]
                    
                    # Если включен лимбо, полностью игнорим новые чанки (0x21) и телепорты сервера (0x3E)
                    if limbo_mode_active and packet_id in [0x21, 0x1F, 0x3E, 0x3C, 0x27]:
                        continue
                    
                    if food_mode_active and packet_id == HEALTH_PACKET_ID:
                        continue
            except Exception:
                pass

            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        writer.close()



def log_to_file(message):
    """Запись команды в файл с временной меткой."""
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open("client_commands.log", "a", encoding="utf-8") as f:
        f.write(f"[{timestamp}] {message}\n")

async def pipe_client_to_server(reader, writer):
    """Поток от Клиента к Серверу с логированием команд."""
    global derp_mode_active, is_player_on_ground, blink_mode_active, server_writer_global
    try:
        while True:
            data = await read_full_packet(reader)
            if not data:
                break
            
            skip_packet = False  # Флаг для пропуска отправки на сервер
            
            # --- ЛОГИРОВАНИЕ КОМАНД И СООБЩЕНИЙ ---
            try:
                idx = 0
                pkt_len, idx = decode_varint(data, idx)
                comp_len, idx = decode_varint(data, idx)
                
                if comp_len == 0 and idx < len(data):
                    packet_id = data[idx]
                    payload = data[idx+1:]
                    
                    # 0x03 - Chat Message, 0x04 - Chat Command
                    if packet_id in [0x03, 0x04]:
                        str_len, str_idx = decode_varint(payload, 0)
                        text = payload[str_idx : str_idx + str_len].decode('utf-8', errors='ignore')
                        log_msg = f"Тип: {'Команда' if packet_id == 0x04 else 'Сообщение'} | Текст: {text}"
                        print(f"[LOG] {log_msg}")
                        log_to_file(log_msg)
                        if text == "pyp":
                            skip_packet = True
                            chat_packet = make_minecraft_packet("\n[PyP] Прокси-сервер PyP привествтует вас!\n $ /pyp - Помощь\n $ /pyp fly - Полёт\n $ /pyp feed - Режим голодa\n $ /pyp blink - Режим Blink\n $ /pyp derp - Режим вращения\n", "Чат (Chat)", "Красный", is_obfuscated=False)
                            for client_writer in active_clients:
                                try:
                                    client_writer.write(chat_packet)
                                    await client_writer.drain()
                                except Exception:
                                    pass
                        if text == "pyp fly":
                            skip_packet = True
                            chat_packet = make_minecraft_packet("\n[PyP] Полёт активирован!\n", "Чат (Chat)", "Красный", is_obfuscated=False)
                            packet = make_fly_packet()
                            for client_writer in active_clients:
                                try:
                                    client_writer.write(chat_packet)
                                    await client_writer.drain()
                                    client_writer.write(packet)
                                    await client_writer.drain()
                                except Exception:
                                    pass
                        if text == "pyp feed":
                            global food_mode_active, result_text, color
                            skip_packet = True
                            food_mode_active = not food_mode_active
                            if food_mode_active:
                                result_text = "\n[PyP] Голод активирован\n"
                                color = "Зеленый"
                            else:
                                result_text = "\n[PyP] Голод деактивирован\n"
                                color = "Красный"
                            chat_packet = make_minecraft_packet(result_text, "Чат (Chat)", color, is_obfuscated=False)
                            for client_writer in active_clients:
                                try:
                                    client_writer.write(chat_packet)
                                    await client_writer.drain()
                                except Exception:
                                    pass
                        if text == "pyp blink":
                            skip_packet = True
                            blink_mode_active = not blink_mode_active
                            if blink_mode_active:
                                result_text = "\n[PyP] Режим Blink активирован\n"
                                color = "Зеленый"
                            else:
                                result_text = "\n[PyP] Режим Blink деактивирован\n"
                                color = "Красный"
                            chat_packet = make_minecraft_packet(result_text, "Чат (Chat)", color, is_obfuscated=False)
                            for client_writer in active_clients:
                                try:
                                    client_writer.write(chat_packet)
                                    await client_writer.drain()
                                except Exception:
                                    pass
                        if text == "pyp derp":
                            skip_packet = True
                            derp_mode_active = not derp_mode_active
                            if derp_mode_active:
                                result_text = "\n[PyP] Режим вращения активирован\n"
                                color = "Зеленый"
                            else:
                                result_text = "\n[PyP] Режим вращения деактивирован\n"
                                color = "Красный"
                            chat_packet = make_minecraft_packet(result_text, "Чат (Chat)", color, is_obfuscated=False)
                            for client_writer in active_clients:
                                try:
                                    client_writer.write(chat_packet)
                                    await client_writer.drain()
                                except Exception:
                                    pass
                        if text == "pyp restart":
                            skip_packet = True
                            chat_packet = make_minecraft_packet("\n[PyP] Перезагрузка скрипта прокси-сервера...\n", "Чат (Chat)", "Красный", is_obfuscated=False)
                            for client_writer in active_clients:
                                try:
                                    client_writer.write(chat_packet)
                                    await client_writer.drain()
                                except Exception:
                                    pass
                            await asyncio.sleep(1.0)
                            if client_writer in active_clients:
                                active_clients.remove(client_writer)
                            server_writer_global = None
                            client_writer.close()
                            tk.destroy()
                            subprocess.Popen(["python", "main.py"])
                        if "pyp calc" in text:
                            if text == "pyp calc":
                                result_text = "\n[PyP] Ошибка: Не указано выражение для вычисления!\n"
                            skip_packet = True
                            cleaned_text = text.replace("pyp calc", "").strip()
                            try:
                                result = eval(cleaned_text, {"__builtins__": {}})
                                result_text = f"\n[PyP] Результат: {result}\n"
                            except Exception as e:
                                result_text = f"\n[PyP] Ошибка в выражении: {e}\n"
                            chat_packet = make_minecraft_packet(result_text, "Чат (Chat)", "Зеленый", is_obfuscated=False)
                            for client_writer in active_clients:
                                try:
                                    client_writer.write(chat_packet)
                                    await client_writer.drain()
                                except Exception:
                                    pass
                            
            except Exception:
                pass
            # -----------------------------------
            
            if skip_packet:
                continue
            
            try:
                idx = 0
                pkt_len, idx = decode_varint(data, idx)
                comp_len, idx = decode_varint(data, idx)
                
                if comp_len == 0 and idx < len(data):
                    packet_id = data[idx]
                    
                    if packet_id in [0x14, 0x15, 0x16, 0x17]:
                        is_player_on_ground = (data[-1] == 0x01)
                        
                    if blink_mode_active:
                        allowed_packets = [0x12, 0x04, 0x07, 0x24, 0x30]
                        if packet_id not in allowed_packets:
                            continue 
                            
                    if derp_mode_active and packet_id == 0x16:
                        continue
            except Exception:
                pass
                    
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        writer.close()

async def handle_client(client_reader, client_writer):
    global active_clients, last_time_packet, server_writer_global
    active_clients.append(client_writer)
    last_time_packet = 0.0
    client_addr = client_writer.get_extra_info('peername')
    print(f"[➕ CONNECT] Новый клиент: {client_addr[0]}:{client_addr[1]}")
    print(f"[*] Игрок успешно зашел через прокси на порт {LOCAL_PORT}!")

    try:
        remote_reader, remote_writer = await asyncio.open_connection(REMOTE_HOST, REMOTE_PORT)
        server_writer_global = remote_writer
        
        for w in (client_writer, remote_writer):
            sock = w.get_extra_info('socket')
            if sock:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        # Запускаем отправку приветствия асинхронно, не блокируя основной процесс
        async def send_welcome():
            await asyncio.sleep(2)
            chat_packet = make_minecraft_packet(f"\n[PyP] Добро пожаловать, {client_addr[0]}!\n $ Вы используете прокси-сервер PyP\n $ используйте /pyp для получения списка команд\n", "Чат (Chat)", "Зеленый", is_obfuscated=False)
            try:
                client_writer.write(chat_packet)
                await client_writer.drain()
            except Exception:
                pass

        asyncio.create_task(send_welcome())

        await asyncio.gather(
            pipe_client_to_server(client_reader, remote_writer),
            pipe_server_to_client(remote_reader, client_writer),
            return_exceptions=True
        )
        #отправка сообщения в майнкрафт чат
        chat_packet = make_minecraft_packet(f"\n[PyP] {client_addr[0]} подключился к прокси!\n", "Чат (Chat)", "Зеленый", is_obfuscated=False)
        for writer in active_clients:
            try:
                writer.write(chat_packet)
                await writer.drain()
            except Exception:
                pass
    except Exception as e:
        print(f"[-] Сетевая ошибка: {e}")
    finally:
        if client_writer in active_clients:
            active_clients.remove(client_writer)
        server_writer_global = None
        client_writer.close()

async def send_diagnostic_pings():
    global active_clients
    if not active_clients:
        return
        
    print("[📊 ТЕСТ] Запуск диагностического опроса сервера...")
    successful_pings = 0
    total_time = 0.0
    count = 15
    
    for i in range(count):
        try:
            start_time = time.time()
            reader, writer = await asyncio.open_connection(REMOTE_HOST, REMOTE_PORT)
            
            handshake = b'\x00' + encode_varint(763) + encode_varint(len(REMOTE_HOST)) + REMOTE_HOST.encode() + bytes([REMOTE_PORT >> 8, REMOTE_PORT & 0xFF]) + b'\x01'
            packet1 = encode_varint(len(handshake)) + handshake
            packet2 = b'\x01\x00'
            
            writer.write(packet1 + packet2)
            await writer.drain()
            await reader.read(512)
            
            end_time = time.time()
            total_time += (end_time - start_time)
            successful_pings += 1
            
            writer.close()
            await writer.wait_closed()
        except Exception:
            break
        await asyncio.sleep(0.02)
        
    if successful_pings > 0:
        avg_ping = (total_time / successful_pings) * 1000
        result_text = f"[PyP] Тест: {successful_pings}/{count} ответов. Ср. отклик: {avg_ping:.1f} мс. Текущий TPS: {current_tps:.2f}"
        color = "Зеленый" if successful_pings == count else "Золотой"
    else:
        result_text = "[PyP] Внимание: Сервер не ответил на пакеты опроса!"
        color = "Красный"

    chat_packet = make_minecraft_packet(result_text, "Чат (Chat)", color, is_obfuscated=False)
    for client_writer in active_clients:
        try:
            client_writer.write(chat_packet)
            await client_writer.drain()
        except Exception:
            pass

def start_network_loop(loop):
    asyncio.set_event_loop(loop)
    server_coro = asyncio.start_server(handle_client, LOCAL_HOST, LOCAL_PORT)
    loop.run_until_complete(server_coro)
    
    loop.create_task(derp_loop_task())
    loop.create_task(food_loop_task())
    
    print(f"[*] Прокси слушает порт {LOCAL_PORT}, перенаправляет на -> {REMOTE_HOST}:{REMOTE_PORT}")
    loop.run_forever()

# --- ГРАФИЧЕСКИЙ ИНТЕРФЕЙС TKINTER ---
def create_gui(loop):
    window = tk.Tk()
    window.title("Minecraft Injector & Proxy Controller")
    window.geometry("540x670")
    window.resizable(False, False)

    # =========================
    # ТЁМНАЯ / СВЕТЛАЯ ТЕМА
    # =========================
    dark_theme = {"enabled": True}

    DARK_BG = "#111111"
    DARK_WIDGET = "#1e1e1e"
    DARK_FG = "white"

    LIGHT_BG = "#f0f0f0"
    LIGHT_WIDGET = "white"
    LIGHT_FG = "black"

    style = ttk.Style()
    style.theme_use("clam")

    def apply_theme():
        if dark_theme["enabled"]:
            bg = DARK_BG
            widget_bg = DARK_WIDGET
            fg = DARK_FG

            combo_bg = "#1e1e1e"
            combo_fg = "white"

            theme_btn.config(
                text="☀ Светлая тема",
                bg="#2b2b2b",
                fg="white"
            )

        else:
            bg = LIGHT_BG
            widget_bg = LIGHT_WIDGET
            fg = LIGHT_FG

            combo_bg = "white"
            combo_fg = "black"

            theme_btn.config(
                text="🌙 Тёмная тема",
                bg="#dddddd",
                fg="black"
            )

        window.configure(bg=bg)

        # ===== ttk Combobox DARK MODE =====
        style.configure(
            "Dark.TCombobox",
            fieldbackground=combo_bg,
            background=combo_bg,
            foreground=combo_fg,
            arrowcolor=combo_fg,
            bordercolor=combo_bg,
            lightcolor=combo_bg,
            darkcolor=combo_bg
        )

        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", combo_bg)],
            background=[("readonly", combo_bg)],
            foreground=[("readonly", combo_fg)]
        )

        mode_combobox.configure(style="Dark.TCombobox")
        color_combobox.configure(style="Dark.TCombobox")

        # ===== Остальные виджеты =====
        for widget in window.winfo_children():
            try:
                if isinstance(widget, tk.Label):
                    widget.configure(
                        bg=bg,
                        fg=fg
                    )

                elif isinstance(widget, tk.Entry):
                    widget.configure(
                        bg=widget_bg,
                        fg=fg,
                        insertbackground=fg
                    )

                elif isinstance(widget, tk.Frame):
                    widget.configure(bg=bg)

            except:
                pass

    def toggle_theme():
        dark_theme["enabled"] = not dark_theme["enabled"]
        apply_theme()

    # =========================
    # TPS LABEL
    # =========================

    tps_label = tk.Label(
        window,
        text="Сервер TPS: --",
        font=("Arial", 13, "bold"),
        fg="darkgreen"
    )
    tps_label.pack(pady=12)

    def update_tps_gui():
        global current_tps, last_time_packet

        if last_time_packet == 0.0:
            tps_label.config(
                text="Сервер TPS: Ожидание входа в игру...",
                fg="gray"
            )
        else:
            color = (
                "green"
                if current_tps > 18.0
                else "orange"
                if current_tps > 14.0
                else "red"
            )

            tps_label.config(
                text=f"Текущий TPS сервера: {current_tps:.2f}",
                fg=color
            )

        window.after(1000, update_tps_gui)

    # =========================
    # INPUTS
    # =========================

    tk.Label(
        window,
        text="Введите текст сообщения:",
        font=("Arial", 10)
    ).pack(pady=3)

    entry = tk.Entry(
        window,
        width=55,
        font=("Arial", 10)
    )
    entry.insert(0, "Привет через Python-прокси!")
    entry.pack(pady=3)

    tk.Label(
        window,
        text="Куда вывести сообщение?:",
        font=("Arial", 10)
    ).pack(pady=3)

    mode_combobox = ttk.Combobox(
        window,
        values=[
            "Чат (Chat)",
            "Полоска над ХП (ActionBar)",
            "Центр экрана (Title)"
        ],
        width=35,
        state="readonly"
    )
    mode_combobox.current(0)
    mode_combobox.pack(pady=3)

    tk.Label(
        window,
        text="Выберите цвет текста:",
        font=("Arial", 10)
    ).pack(pady=3)

    color_combobox = ttk.Combobox(
        window,
        values=list(COLOR_MAP.keys()),
        width=35,
        state="readonly"
    )
    color_combobox.current(0)
    color_combobox.pack(pady=3)

    # =========================
    # INJECT BUTTON
    # =========================

    def on_inject_click():
        global active_clients

        if not active_clients:
            info_label.config(
                text="Ошибка: Сначала зайдите на server через прокси!",
                fg="red"
            )
            return

        text_to_inject = entry.get()

        if not text_to_inject:
            return

        packet = make_minecraft_packet(
            text_to_inject,
            mode_combobox.get(),
            color_combobox.get(),
            is_obfuscated=False
        )

        for client_writer in active_clients:
            try:
                client_writer.write(packet)

                info_label.config(
                    text=f"Успешно отправлено в {mode_combobox.get()}!",
                    fg="green"
                )

            except Exception:
                pass

    btn = tk.Button(
        window,
        text="🚀 ВПРЫСНУТЬ В ИГРУ",
        command=on_inject_click,
        bg="#2E4053",
        fg="white",
        font=("Arial", 10, "bold")
    )
    btn.pack(pady=6)

    # =========================
    # FLY BUTTON
    # =========================

    def on_fly_click():
        global active_clients

        if not active_clients:
            info_label.config(
                text="Ошибка: Сначала зайдите на сервер!",
                fg="red"
            )
            return

        packet = make_fly_packet()

        for client_writer in active_clients:
            try:
                client_writer.write(packet)

                info_label.config(
                    text="🕊️ Пакет способностей полета отправлен!",
                    fg="green"
                )

            except Exception as e:
                print(f"[-] Ошибка отправки: {e}")

    fly_btn = tk.Button(
        window,
        text="🕊️ ВКЛЮЧИТЬ ПОЛЕТ (CLIENT-SIDE FLY)",
        command=on_fly_click,
        bg="#27AE60",
        fg="white",
        font=("Arial", 11, "bold")
    )
    fly_btn.pack(pady=4)

    # =========================
    # FOOD BUTTON
    # =========================

    def toggle_food_mode():
        global food_mode_active

        food_mode_active = not food_mode_active

        if food_mode_active:
            food_btn.config(
                text="🛑 ГОЛОД ЗАБЛОКИРОВАН НА 20 (ACTIVE)",
                bg="#E74C3C"
            )

            info_label.config(
                text="🍖 Сырость зафиксирована.",
                fg="#D35400"
            )

            if active_clients:
                p = make_health_food_packet()

                for cw in active_clients:
                    try:
                        cw.write(p)
                    except:
                        pass
        else:
            food_btn.config(
                text="🍖 ЗАФИКСИРОВАТЬ ГОЛОД НА 20",
                bg="#D35400"
            )

    food_btn = tk.Button(
        window,
        text="🍖 ЗАФИКСИРОВАТЬ ГОЛОД НА 20",
        command=toggle_food_mode,
        bg="#D35400",
        fg="white",
        font=("Arial", 11, "bold")
    )
    food_btn.pack(pady=4)

    # =========================
    # BLINK BUTTON
    # =========================

    def toggle_blink_mode():
        global blink_mode_active

        blink_mode_active = not blink_mode_active

        if blink_mode_active:
            blink_btn.config(
                text="🛑 BLINK ACTIVE",
                bg="#E74C3C"
            )
        else:
            blink_btn.config(
                text="👻 ВКЛЮЧИТЬ BLINK",
                bg="#2980B9"
            )

    blink_btn = tk.Button(
        window,
        text="👻 ВКЛЮЧИТЬ BLINK",
        command=toggle_blink_mode,
        bg="#2980B9",
        fg="white",
        font=("Arial", 11, "bold")
    )
    blink_btn.pack(pady=4)

    # =========================
    # DERP BUTTON
    # =========================

    def toggle_derp():
        global derp_mode_active

        derp_mode_active = not derp_mode_active

        if derp_mode_active:
            derp_btn.config(
                text="🛑 DERP ACTIVE",
                bg="#E74C3C"
            )
        else:
            derp_btn.config(
                text="🔄 ВКЛЮЧИТЬ DERP",
                bg="#8E44AD"
            )

    derp_btn = tk.Button(
        window,
        text="🔄 ВКЛЮЧИТЬ DERP",
        command=toggle_derp,
        bg="#8E44AD",
        fg="white",
        font=("Arial", 11, "bold")
    )
    derp_btn.pack(pady=4)

    # =========================
    # CHAOS BUTTON
    # =========================

    def on_chaos_click():
        global active_clients

        if not active_clients:
            return

        chaos_text = "SYSTEM_OVERFLOW_MATRIX_DATA_DUMP_777"

        chat_packet = make_minecraft_packet(
            chaos_text,
            "Чат (Chat)",
            "Красный",
            is_obfuscated=True
        )

        for client_writer in active_clients:
            try:
                client_writer.write(chat_packet)

                info_label.config(
                    text="🔥 ХАОС ОБФУСКАЦИИ ЗАПУЩЕН!",
                    fg="darkred"
                )

            except Exception:
                pass

    chaos_btn = tk.Button(
        window,
        text="⚠️ ЗАПУСТИТЬ ХАОС",
        command=on_chaos_click,
        bg="#922B21",
        fg="white",
        font=("Arial", 11, "bold")
    )
    chaos_btn.pack(pady=4)

    # =========================
    # TEST BUTTON
    # =========================

    def trigger_test():
        if not active_clients:
            return

        asyncio.run_coroutine_threadsafe(
            send_diagnostic_pings(),
            loop
        )

    test_btn = tk.Button(
        window,
        text="📊 Диагностический опрос",
        command=trigger_test,
        bg="#34495E",
        fg="white",
        font=("Arial", 9, "bold")
    )
    test_btn.pack(pady=6)

    # =========================
    # INFO LABEL
    # =========================

    info_label = tk.Label(
        window,
        text="Ожидание подключения игрока...",
        font=("Arial", 8),
        fg="gray"
    )
    info_label.pack(pady=4)

    # =========================
    # THEME BUTTON
    # =========================

    theme_btn = tk.Button(
        window,
        text="☀ Светлая тема",
        command=toggle_theme,
        font=("Arial", 9, "bold"),
        relief="flat",
        cursor="hand2"
    )

    theme_btn.place(
        relx=1.0,
        rely=1.0,
        x=-15,
        y=-15,
        anchor="se"
    )

    # =========================
    # APPLY THEME
    # =========================

    apply_theme()
    update_tps_gui()

    window.mainloop()
        
if __name__ == '__main__':
    net_loop = asyncio.new_event_loop()
    net_thread = threading.Thread(target=start_network_loop, args=(net_loop,), daemon=True)
    net_thread.start()
    
    create_gui(net_loop)