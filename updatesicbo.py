import os
import json
import random
import sqlite3
import logging
import asyncio
from datetime import datetime, timedelta
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, filters, ContextTypes

# Cấu hình
BOT_TOKEN = "YOUR_BOT_TOKEN"
ADMIN_USER_ID = 123456789  # ID của admin
ADMIN_ACCOUNT_NUMBER = "123456789"  # Số tài khoản admin
MIN_WITHDRAW = 200
BET_AMOUNTS = [5, 10, 20, 50, 100, 200, 500]
DATABASE_NAME = "sicbo_bot.db"
GAME_DURATION = 60  # Thời gian chờ kết quả: 60 giây

# Biến toàn cục để quản lý trạng thái game
current_game_state = "waiting"  # waiting, betting, counting, finished
game_start_time = None
countdown_task = None

# Thiết lập logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)

# Khởi tạo database
def init_database():
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    
    # Bảng người dùng
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            balance REAL DEFAULT 0,
            total_deposit REAL DEFAULT 0,
            total_withdraw REAL DEFAULT 0,
            total_bet REAL DEFAULT 0,
            total_win REAL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Bảng lịch sử giao dịch
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            type TEXT, -- 'deposit', 'withdraw', 'bet', 'win', 'lose', 'refund'
            amount REAL,
            status TEXT DEFAULT 'pending', -- 'pending', 'completed', 'rejected'
            details TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Bảng lịch sử game
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS game_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            result TEXT, -- 'tai', 'xiu'
            bets_tai REAL DEFAULT 0,
            bets_xiu REAL DEFAULT 0,
            total_players INTEGER DEFAULT 0,
            refund_amount REAL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Bảng cược hiện tại
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS current_bets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            bet_type TEXT, -- 'tai', 'xiu'
            amount REAL,
            original_amount REAL, -- Số tiền gốc trước khi cân bằng
            is_all_in BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Bảng mã khuyến mãi
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS promo_codes (
            code TEXT PRIMARY KEY,
            amount REAL,
            max_uses INTEGER,
            used_count INTEGER DEFAULT 0,
            expires_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Bảng sử dụng mã khuyến mãi
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS promo_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            code TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    conn.commit()
    conn.close()

# Hàm tiện ích database
def get_user(user_id):
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
    user = cursor.fetchone()
    conn.close()
    return user

def update_user_balance(user_id, amount):
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
    conn.commit()
    conn.close()

def add_transaction(user_id, type, amount, details="", status="completed"):
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO transactions (user_id, type, amount, details, status) VALUES (?, ?, ?, ?, ?)",
        (user_id, type, amount, details, status)
    )
    conn.commit()
    conn.close()

# Hàm cân bằng tiền cược
async def balance_bets():
    """Cân bằng tiền cược giữa hai bên Tài và Xỉu"""
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    
    # Tính tổng cược mỗi bên
    cursor.execute("SELECT SUM(amount) FROM current_bets WHERE bet_type = 'tai'")
    total_tai = cursor.fetchone()[0] or 0
    
    cursor.execute("SELECT SUM(amount) FROM current_bets WHERE bet_type = 'xiu'")
    total_xiu = cursor.fetchone()[0] or 0
    
    # Tính chênh lệch
    difference = abs(total_tai - total_xiu)
    
    if difference == 0:
        conn.close()
        return 0  # Đã cân bằng
    
    # Xác định bên nào nhiều hơn và bên nào ít hơn
    if total_tai > total_xiu:
        higher_side = 'tai'
        lower_side = 'xiu'
        higher_total = total_tai
        lower_total = total_xiu
    else:
        higher_side = 'xiu'
        lower_side = 'tai'
        higher_total = total_xiu
        lower_total = total_tai
    
    # Tính số tiền cần hoàn (50% chênh lệch để cân bằng)
    refund_amount = difference / 2
    
    # Lấy danh sách người chơi bên nhiều hơn (sắp xếp theo số tiền cược lớn nhất)
    cursor.execute("""
        SELECT user_id, amount, id 
        FROM current_bets 
        WHERE bet_type = ? 
        ORDER BY amount DESC
    """, (higher_side,))
    higher_bets = cursor.fetchall()
    
    total_refunded = 0
    refund_details = []
    
    # Hoàn tiền cho người chơi bên nhiều hơn (từ người cược lớn nhất)
    for bet in higher_bets:
        user_id, amount, bet_id = bet
        
        if total_refunded >= refund_amount:
            break
        
        # Tính số tiền cần hoàn cho người chơi này
        player_refund = min(amount * 0.5, refund_amount - total_refunded)
        
        if player_refund > 0:
            # Cập nhật số tiền cược mới
            new_amount = amount - player_refund
            cursor.execute("UPDATE current_bets SET amount = ?, original_amount = ? WHERE id = ?", 
                          (new_amount, amount, bet_id))
            
            # Hoàn tiền cho người chơi
            update_user_balance(user_id, player_refund)
            add_transaction(user_id, "refund", player_refund, 
                          f"Hoàn tiền cân bằng cược {higher_side}")
            
            total_refunded += player_refund
            refund_details.append({
                'user_id': user_id,
                'original_bet': amount,
                'refunded': player_refund,
                'new_bet': new_amount
            })
    
    # Cập nhật tổng cược sau khi cân bằng
    cursor.execute("SELECT SUM(amount) FROM current_bets WHERE bet_type = 'tai'")
    new_total_tai = cursor.fetchone()[0] or 0
    
    cursor.execute("SELECT SUM(amount) FROM current_bets WHERE bet_type = 'xiu'")
    new_total_xiu = cursor.fetchone()[0] or 0
    
    conn.commit()
    conn.close()
    
    # Gửi thông báo hoàn tiền cho người chơi
    await notify_refund_players(refund_details, higher_side)
    
    return total_refunded

async def notify_refund_players(refund_details, bet_side):
    """Thông báo hoàn tiền cho người chơi"""
    for detail in refund_details:
        user_id = detail['user_id']
        try:
            # Lấy thông tin user
            user = get_user(user_id)
            if user:
                await application.bot.send_message(
                    user_id,
                    f"💰 **THÔNG BÁO HOÀN TIỀN CÂN BẰNG**\n\n"
                    f"Để đảm bảo công bằng cho tất cả người chơi, hệ thống đã hoàn một phần tiền cược:\n"
                    f"• Cược gốc: {detail['original_bet']:,}K vào {bet_side.upper()}\n"
                    f"• Hoàn lại: {detail['refunded']:,}K\n"
                    f"• Cược hiện tại: {detail['new_bet']:,}K\n\n"
                    f"Tiền đã được cộng lại vào số dư tài khoản."
                )
        except Exception as e:
            logging.error(f"Không thể gửi thông báo hoàn tiền cho user {user_id}: {e}")

# Hàm quản lý game state
def start_new_game():
    global current_game_state, game_start_time
    current_game_state = "betting"
    game_start_time = datetime.now()

async def finish_game_and_calculate_results(application):
    global current_game_state
    
    current_game_state = "counting"
    
    # THỰC HIỆN CÂN BẰNG TIỀN CƯỢC TRƯỚC KHI TÍNH KẾT QUẢ
    total_refunded = await balance_bets()
    
    # Lấy tất cả cược hiện tại (sau khi cân bằng)
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM current_bets")
    all_bets = cursor.fetchall()
    
    # Tính tổng cược mỗi cửa sau cân bằng
    total_tai = sum(bet[3] for bet in all_bets if bet[2] == 'tai')  # bet[3] là amount
    total_xiu = sum(bet[3] for bet in all_bets if bet[2] == 'xiu')
    total_players = len(all_bets)
    
    # Logic kết quả với tính năng đặc biệt
    result = calculate_game_result(all_bets, total_tai, total_xiu)
    
    # Lưu kết quả game
    cursor.execute(
        "INSERT INTO game_history (result, bets_tai, bets_xiu, total_players, refund_amount) VALUES (?, ?, ?, ?, ?)",
        (result, total_tai, total_xiu, total_players, total_refunded)
    )
    game_id = cursor.lastrowid
    
    # Xử lý thắng/thua cho từng người chơi
    for bet in all_bets:
        bet_id, user_id, bet_type, amount, original_amount, is_all_in, created_at = bet
        
        if bet_type == result:
            # THẮNG
            win_amount = amount  # Tỷ lệ 1:1
            update_user_balance(user_id, win_amount + amount)  # Trả lại tiền cược + thưởng
            add_transaction(user_id, "win", win_amount, f"Thắng cược {bet_type}")
            
            # Cập nhật thống kê
            cursor.execute("UPDATE users SET total_win = total_win + ? WHERE user_id = ?", (win_amount, user_id))
            
            # Thông báo cho người chơi
            try:
                await application.bot.send_message(
                    user_id,
                    f"🎉 **CHÚC MỪNG! BẠN ĐÃ THẮNG** 🎉\n\n"
                    f"Kết quả: **{result.upper()}**\n"
                    f"Tiền cược: {amount:,}K\n"
                    f"Tiền thưởng: {win_amount:,}K\n"
                    f"Tổng nhận: {win_amount + amount:,}K\n\n"
                    f"💰 Số dư đã được cập nhật!"
                )
            except Exception as e:
                logging.error(f"Không thể gửi thông báo thắng cho user {user_id}: {e}")
        else:
            # THUA - không cần làm gì vì tiền đã trừ khi đặt cược
            add_transaction(user_id, "lose", amount, f"Thua cược {bet_type}")
            
            # Thông báo cho người chơi
            try:
                await application.bot.send_message(
                    user_id,
                    f"❌ **RẤT TIẾC! BẠN ĐÃ THUA** ❌\n\n"
                    f"Kết quả: **{result.upper()}**\n"
                    f"Tiền cược: {amount:,}K\n"
                    f"Chúc bạn may mắn lần sau!"
                )
            except Exception as e:
                logging.error(f"Không thể gửi thông báo thua cho user {user_id}: {e}")
    
    # Xóa tất cả cược hiện tại
    cursor.execute("DELETE FROM current_bets")
    conn.commit()
    conn.close()
    
    current_game_state = "waiting"
    
    # Thông báo kết quả tổng quan
    await broadcast_game_result(application, result, total_tai, total_xiu, total_players, total_refunded)
    
    # Tự động bắt đầu game mới sau 5 giây
    await asyncio.sleep(5)
    start_new_game()

async def broadcast_game_result(application, result, total_tai, total_xiu, total_players, total_refunded):
    """Thông báo kết quả game đến tất cả người chơi đã tham gia"""
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT DISTINCT user_id FROM current_bets")
    players = cursor.fetchall()
    conn.close()
    
    result_icon = "⚫" if result == "tai" else "⚪"
    refund_info = f"\n💰 Hoàn tiền cân bằng: {total_refunded:,}K" if total_refunded > 0 else ""
    
    message = (
        f"🎰 **KẾT QUẢ TÀI XỈU** 🎰\n\n"
        f"{result_icon} **KẾT QUẢ: {result.upper()}** {result_icon}\n\n"
        f"📊 Thống kê:\n"
        f"• 👥 Tổng người chơi: {total_players}\n"
        f"• 💰 Tổng cược Tài: {total_tai:,}K\n"
        f"• 💰 Tổng cược Xỉu: {total_xiu:,}K"
        f"{refund_info}\n\n"
        f"Vòng mới sẽ bắt đầu sau 5 giây..."
    )
    
    for player in players:
        user_id = player[0]
        try:
            await application.bot.send_message(user_id, message, parse_mode="Markdown")
        except Exception as e:
            logging.error(f"Không thể gửi kết quả cho user {user_id}: {e}")

def calculate_game_result(all_bets, total_tai, total_xiu):
    """Tính toán kết quả game với logic đặc biệt"""
    
    # Kiểm tra All In - nếu có All In thì auto thua
    all_in_bets = [bet for bet in all_bets if bet[5]]  # bet[5] là is_all_in
    
    if all_in_bets:
        # All In auto thua - trả về kết quả ngược lại
        all_in_type = all_in_bets[0][2]  # Loại cược All In
        return "xiu" if all_in_type == "tai" else "tai"
    
    # Kiểm tra giới hạn thắng 100x số tiền nạp
    for bet in all_bets:
        bet_id, user_id, bet_type, amount, original_amount, is_all_in, created_at = bet
        user = get_user(user_id)
        if user:
            total_deposit = user[4]  # total_deposit
            potential_win = amount  # 1:1 ratio
            max_allowed_win = total_deposit * 100
            
            if potential_win > max_allowed_win:
                # Nếu thắng vượt quá 100x số nạp, auto thua
                return "xiu" if bet_type == "tai" else "tai"
    
    # Tỉ lệ thắng ngẫu nhiên nhưng cân bằng
    random_factor = random.random()
    
    # Điều chỉnh tỉ lệ dựa trên tổng cược để cân bằng hệ thống
    balance_threshold = 1.2  # Ngưỡng chênh lệch 20%
    
    if total_tai > total_xiu * balance_threshold:
        # Nếu cược Tài nhiều hơn Xỉu 20% -> tăng tỉ lệ Xỉu
        return "xiu" if random_factor < 0.6 else "tai"
    elif total_xiu > total_tai * balance_threshold:
        # Nếu cược Xỉu nhiều hơn Tài 20% -> tăng tỉ lệ Tài
        return "tai" if random_factor < 0.6 else "xiu"
    else:
        # Tỉ lệ cân bằng - random 50/50
        return "tai" if random.random() < 0.5 else "xiu"

# Cập nhật hàm hiển thị game interface để hiển thị thông tin cân bằng
async def show_game_interface(query, context):
    user_id = query.from_user.id
    user = get_user(user_id)
    balance = user[3] if user else 0
    
    # Lấy thông tin cược hiện tại
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    
    # Lấy tổng cược hiện tại
    cursor.execute("SELECT SUM(amount) FROM current_bets WHERE bet_type = 'tai'")
    total_tai = cursor.fetchone()[0] or 0
    
    cursor.execute("SELECT SUM(amount) FROM current_bets WHERE bet_type = 'xiu'")
    total_xiu = cursor.fetchone()[0] or 0
    
    # Tính chênh lệch
    difference = abs(total_tai - total_xiu)
    needs_balancing = difference > 0
    
    # Lấy cược của user hiện tại
    cursor.execute("SELECT * FROM current_bets WHERE user_id = ?", (user_id,))
    user_bet = cursor.fetchone()
    
    conn.close()
    
    # Thông tin cân bằng
    balance_info = ""
    if needs_balancing:
        if total_tai > total_xiu:
            balance_info = f"⚖️ Cần cân bằng: Tài cao hơn {difference:,}K\n"
        else:
            balance_info = f"⚖️ Cần cân bằng: Xỉu cao hơn {difference:,}K\n"
    
    # ... [phần còn lại của hàm giữ nguyên] ...
    
    message_text = (
        f"🎰 TÀI XỈU SIC BO 🎰\n\n"
        f"{status_info}"
        f"{balance_info}"
        f"💰 Số dư: {balance:,}K\n\n"
        f"📊 Lịch sử:\n{result_display}\n\n"
        f"Chọn TÀI/XỈU và mức cược:"
    )
    
    await query.edit_message_text(
        message_text,
        reply_markup=reply_markup,
        parse_mode="Markdown"
    )

# Cập nhật hàm đặt cược để kiểm tra cân bằng
async def place_bet(query, context, user_id, bet_type, amount):
    # Kiểm tra lại trạng thái game
    global current_game_state
    if current_game_state != "betting":
        await query.answer("❌ Đã hết thời gian đặt cược!", show_alert=True)
        await show_game_interface(query, context)
        return
    
    user = get_user(user_id)
    balance = user[3] if user else 0
    
    if balance < amount:
        await query.answer("Số dư không đủ để đặt cược!", show_alert=True)
        return
    
    # Kiểm tra xem user đã cược chưa
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM current_bets WHERE user_id = ?", (user_id,))
    existing_bet = cursor.fetchone()
    
    if existing_bet:
        # Hoàn tiền cược cũ
        update_user_balance(user_id, existing_bet[3])  # existing_bet[3] là amount
        # Xóa cược cũ
        cursor.execute("DELETE FROM current_bets WHERE user_id = ?", (user_id,))
    
    # Cập nhật số dư
    update_user_balance(user_id, -amount)
    add_transaction(user_id, "bet", amount, f"Cược {bet_type}")
    
    # Lưu cược hiện tại với original_amount
    cursor.execute(
        "INSERT INTO current_bets (user_id, bet_type, amount, original_amount) VALUES (?, ?, ?, ?)",
        (user_id, bet_type, amount, amount)
    )
    conn.commit()
    conn.close()
    
    # KIỂM TRA VÀ CÂN BẰNG NGAY LẬP TỨC NẾU CẦN
    await check_and_balance_immediately(context.application)
    
    await query.answer(f"✅ Đã đặt cược {amount}K vào {bet_type.upper()}!", show_alert=True)
    await show_game_interface(query, context)

async def check_and_balance_immediately(application):
    """Kiểm tra và cân bằng ngay lập tức nếu chênh lệch lớn"""
    conn = sqlite3.connect(DATABASE_NAME)
    cursor = conn.cursor()
    
    cursor.execute("SELECT SUM(amount) FROM current_bets WHERE bet_type = 'tai'")
    total_tai = cursor.fetchone()[0] or 0
    
    cursor.execute("SELECT SUM(amount) FROM current_bets WHERE bet_type = 'xiu'")
    total_xiu = cursor.fetchone()[0] or 0
    
    conn.close()
    
    # Ngưỡng cân bằng: chênh lệch > 50% của bên nhỏ hơn
    smaller_side = min(total_tai, total_xiu)
    difference = abs(total_tai - total_xiu)
    
    if smaller_side > 0 and difference > smaller_side * 0.5:
        # Cân bằng ngay lập tức
        await balance_bets()

# ... [các hàm khác giữ nguyên] ...

# Hàm chính
def main():
    # Khởi tạo database
    init_database()
    
    # Khởi tạo game state
    start_new_game()
    
    # Tạo ứng dụng
    application = Application.builder().token(BOT_TOKEN).build()
    
    # Thêm handlers
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CallbackQueryHandler(button_handler, pattern="^(play_game|deposit|withdraw|check_balance|leaderboard|history|enter_promo|admin_panel|back_to_menu|bet_.*|all_in_.*|confirm_all_in|cancel_all_in)$"))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_withdraw))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_promo_code))
    
    # Chạy bot
    application.run_polling()

if __name__ == "__main__":
    main()