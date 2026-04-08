from flask import Flask, render_template, request
from flask_socketio import SocketIO, emit
import random
import threading
import copy

app = Flask(__name__)
app.config['SECRET_KEY'] = 'easy-seat-secret'
socketio = SocketIO(app, cors_allowed_origins="*")

# --------------- State ---------------

state_lock = threading.Lock()

MAX_PARTICIPANTS = 3

INITIAL_STATE = {
    "phase": "waiting",       # waiting | ready | lottery | selecting | done
    "participants": [],       # [{"name": str, "sid": str, "order": int|None}]
    "lottery_result": [],     # ordered list of names after lottery
    "current_turn": 0,        # index into lottery_result
    "seats": [None] * 10,    # seats[0..4] = row A, seats[5..9] = row B
}

state = copy.deepcopy(INITIAL_STATE)


def get_state_for_client():
    """Return state safe for JSON, hiding sids."""
    with state_lock:
        return {
            "phase": state["phase"],
            "participants": [
                {"name": p["name"], "order": p["order"]}
                for p in state["participants"]
            ],
            "lottery_result": state["lottery_result"],
            "current_turn": state["current_turn"],
            "seats": state["seats"],
            "current_picker": (
                state["lottery_result"][state["current_turn"]]
                if state["phase"] == "selecting" and state["current_turn"] < len(state["lottery_result"])
                else None
            ),
            "max_participants": MAX_PARTICIPANTS,
        }


def reset_state():
    global state
    state = copy.deepcopy(INITIAL_STATE)


def find_participant_by_sid(sid):
    for p in state["participants"]:
        if p["sid"] == sid:
            return p
    return None


def find_participant_by_name(name):
    for p in state["participants"]:
        if p["name"] == name:
            return p
    return None


# --------------- Routes ---------------

@app.route('/')
def index():
    return render_template('index.html')


@app.route('/admin')
def admin():
    return render_template('admin.html')


# --------------- SocketIO Events ---------------

@socketio.on('connect')
def handle_connect():
    emit('state_update', get_state_for_client())


@socketio.on('join')
def handle_join(data):
    name = data.get('name', '').strip()
    if not name:
        emit('error', {'message': '名字不能为空'})
        return
    if len(name) > 20:
        emit('error', {'message': '名字不能超过20个字符'})
        return

    with state_lock:
        if state["phase"] not in ("waiting", "ready"):
            emit('error', {'message': '当前不在报名阶段'})
            return

        existing = find_participant_by_name(name)
        if existing:
            # Reconnection: update sid
            existing["sid"] = request.sid
            socketio.emit('state_update', get_state_for_client())
            return

        if len(state["participants"]) >= MAX_PARTICIPANTS:
            emit('error', {'message': '人数已满'})
            return

        state["participants"].append({
            "name": name,
            "sid": request.sid,
            "order": None,
        })

        if len(state["participants"]) >= MAX_PARTICIPANTS:
            state["phase"] = "ready"

    socketio.emit('state_update', get_state_for_client())


@socketio.on('admin_start_lottery')
def handle_start_lottery():
    with state_lock:
        if state["phase"] != "ready":
            emit('error', {'message': f'需要{MAX_PARTICIPANTS}人就绪才能开始摇号'})
            return

        # Generate random order
        orders = list(range(1, MAX_PARTICIPANTS + 1))
        random.shuffle(orders)

        for i, p in enumerate(state["participants"]):
            p["order"] = orders[i]

        # Sort by order for lottery_result
        sorted_participants = sorted(state["participants"], key=lambda p: p["order"])
        state["lottery_result"] = [p["name"] for p in sorted_participants]
        state["phase"] = "lottery"

    # Broadcast lottery data for animation
    client_state = get_state_for_client()
    lottery_data = {
        "results": [
            {"name": p["name"], "order": p["order"]}
            for p in state["participants"]
        ]
    }
    socketio.emit('lottery_start', lottery_data)
    socketio.emit('state_update', client_state)

    # Background task: transition to selecting after animation
    socketio.start_background_task(lottery_transition_task)


def lottery_transition_task():
    socketio.sleep(15)  # wait for animation to finish
    with state_lock:
        if state["phase"] == "lottery":
            state["phase"] = "selecting"
            state["current_turn"] = 0
    socketio.emit('state_update', get_state_for_client())


@socketio.on('select_seat')
def handle_select_seat(data):
    seat_index = data.get('seat_index')
    if seat_index is None or not isinstance(seat_index, int) or seat_index < 0 or seat_index > 9:
        emit('error', {'message': '无效的座位'})
        return

    with state_lock:
        if state["phase"] != "selecting":
            emit('error', {'message': '当前不在选座阶段'})
            return

        if state["current_turn"] >= len(state["lottery_result"]):
            emit('error', {'message': '选座已结束'})
            return

        current_name = state["lottery_result"][state["current_turn"]]
        caller = find_participant_by_sid(request.sid)
        if not caller or caller["name"] != current_name:
            emit('error', {'message': '还没轮到你选座'})
            return

        if state["seats"][seat_index] is not None:
            emit('error', {'message': '该座位已被选择'})
            return

        state["seats"][seat_index] = current_name
        state["current_turn"] += 1

        if state["current_turn"] >= MAX_PARTICIPANTS:
            state["phase"] = "done"

    socketio.emit('state_update', get_state_for_client())


@socketio.on('admin_reset')
def handle_admin_reset():
    with state_lock:
        reset_state()
    socketio.emit('state_update', get_state_for_client())


@socketio.on('disconnect')
def handle_disconnect():
    with state_lock:
        if state["phase"] in ("waiting", "ready"):
            state["participants"] = [
                p for p in state["participants"] if p["sid"] != request.sid
            ]
            if len(state["participants"]) < MAX_PARTICIPANTS:
                state["phase"] = "waiting"
    socketio.emit('state_update', get_state_for_client())


# --------------- Entry Point ---------------

if __name__ == '__main__':
    socketio.run(app, host='0.0.0.0', port=5000, debug=True, allow_unsafe_werkzeug=True)
