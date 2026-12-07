import asyncio
import csv
import os
from datetime import datetime
from bleak import BleakScanner, BleakClient

# 深達威 SNDWAY 藍牙特徵值 UUID (FFB2)
CHAR_FFB2_UUID = "0000ffb2-0000-1000-8000-00805f9b34fb"

# 遠端觸發按鍵指令: "ATK001#" (41 54 4B 30 30 31 23)
CMD_TRIGGER = b"ATK001#"

# 輸出 CSV 檔案名稱
CSV_FILENAME = "sndway_measurements.csv"

# 用於接收非同步測量結果的事件與變數
measure_event = asyncio.Event()
latest_distance_mm = None


def parse_distance_packet(data: bytearray):
    """解析測距儀回傳的 9-Byte 距離封包"""
    # 檢查封包格式: 長度為 9、開頭為 'ATD' (0x41 0x54 0x44)、結尾為 '#' (0x23)
    if len(data) == 9 and data[0:3] == b"ATD" and data[8] == 0x23:
        d1, d2, d3, d4 = data[3], data[4], data[5], data[6]
        checksum = data[7]

        # 驗證校驗碼: (D1 + D2 + D3 + D4) & 0xFF
        calc_checksum = (d1 + d2 + d3 + d4) & 0xFF
        if calc_checksum != checksum:
            print(f"⚠️ 校驗碼錯誤！收到: {checksum:#04x}, 計算: {calc_checksum:#04x}")
            return None

        # 計算大端序 32-bit 整數 (單位: mm)
        distance_mm = (d1 << 24) | (d2 << 16) | (d3 << 8) | d4
        return distance_mm
    return None


def notification_handler(sender, data: bytearray):
    """處理從 FFB2 接收到的 Notify 通知封包"""
    global latest_distance_mm
    distance_mm = parse_distance_packet(data)
    if distance_mm is not None:
        latest_distance_mm = distance_mm
        measure_event.set()


def save_to_csv(filename: str, dist_m: float, dist_cm: float, dist_mm: int, note: str = ""):
    """將測量數據附加寫入 CSV 檔案 (使用 utf-8-sig 確保 Excel 開啟不亂碼)"""
    file_exists = os.path.isfile(filename)
    with open(filename, mode="a", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow(["測量時間", "公尺 (m)", "公分 (cm)", "毫米 (mm)", "備註"])
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        writer.writerow([now_str, f"{dist_m:.3f}", f"{dist_cm:.1f}", dist_mm, note])


async def trigger_measurement(client: BleakClient):
    """模擬手機 App 連續發送兩次 ATK001# 觸發單次測距"""
    global latest_distance_mm
    latest_distance_mm = None
    measure_event.clear()

    # 第 1 次發送: 喚醒雷射紅點
    await client.write_gatt_char(CHAR_FFB2_UUID, CMD_TRIGGER, response=False)
    await asyncio.sleep(0.1)  # 間隔 100ms (Wireshark 日誌中約為 50~150ms)

    # 第 2 次發送: 執行測量並回傳數據
    await client.write_gatt_char(CHAR_FFB2_UUID, CMD_TRIGGER, response=False)

    try:
        # 等待最多 5 秒接收測量結果
        await asyncio.wait_for(measure_event.wait(), timeout=5.0)
        return latest_distance_mm
    except asyncio.TimeoutError:
        return None


async def main():
    print("🔍 正在掃描深達威測距儀 (SNDWAY)...")
    device = await BleakScanner.find_device_by_filter(
        lambda d, ad: d.name and "SNDWAY" in d.name.upper(),
        timeout=10.0
    )

    if not device:
        print("❌ 找不到 SNDWAY 測距儀，請確認儀器已開機且未連接其他手機。")
        return

    print(f"✅ 找到裝置: {device.name} ({device.address})，正在連線...")

    async with BleakClient(device) as client:
        print("🔗 連線成功！正在啟用數據監聽...")
        await client.start_notify(CHAR_FFB2_UUID, notification_handler)

        print("\n" + "=" * 50)
        print("🎯 操作說明：")
        print("  • 直接按 [Enter] 鍵：遠端觸發雷射測距並存檔")
        print("  • 輸入文字後按 [Enter]：觸發測距並將文字存為「備註」")
        print("  • 也可直接按測距儀「實體按鍵」，程式一樣會自動記錄！")
        print("  • 輸入 q 後按 [Enter]：結束程式")
        print("=" * 50 + "\n")

        # 啟動背景任務監聽「手動按實體按鍵」回傳的數值
        async def manual_button_watcher():
            while client.is_connected:
                await asyncio.sleep(0.1)
                if measure_event.is_set() and latest_distance_mm is not None:
                    # 確保不是由 trigger_measurement 正在處理的數值
                    await asyncio.sleep(0.05)
                    if measure_event.is_set() and latest_distance_mm is not None:
                        mm = latest_distance_mm
                        measure_event.clear()
                        m, cm = mm / 1000.0, mm / 10.0
                        print(f"\n📥 [實體按鍵測量] 距離: {m:.3f} m ({cm:.1f} cm)")
                        save_to_csv(CSV_FILENAME, m, cm, mm, "實體按鍵")
                        print(f"💾 已存入 {CSV_FILENAME}\n請按 [Enter] 繼續測量: ", end="", flush=True)

        watcher_task = asyncio.create_task(manual_button_watcher())

        try:
            while True:
                user_input = await asyncio.to_thread(input, "請按 [Enter] 觸發測量 (或輸入備註 / q 離開): ")
                if user_input.strip().lower() == "q":
                    print("👋 正在斷開連線並結束程式...")
                    break

                print("📡 發送測量指令中...")
                mm = await trigger_measurement(client)

                if mm is not None:
                    measure_event.clear()  # 避免背景任務重複記錄
                    dist_m = mm / 1000.0
                    dist_cm = mm / 10.0
                    print(f"📏 測量結果: {dist_m:.3f} 公尺 ({dist_cm:.1f} 公分)")
                    save_to_csv(CSV_FILENAME, dist_m, dist_cm, mm, user_input.strip())
                    print(f"💾 已成功寫入 {CSV_FILENAME}\n")
                else:
                    print("⚠️ 測量逾時（可能雷射剛從休眠喚醒，請再按一次 Enter 重試）。\n")
        finally:
            watcher_task.cancel()
            await client.stop_notify(CHAR_FFB2_UUID)


if __name__ == "__main__":
    # 確保 Windows 11 藍牙與鍵盤輸入並行穩定
    asyncio.run(main())
