"""等 8765 就绪后自动打开浏览器（供 start.bat 后台调用）"""
import socket, time, webbrowser

for _ in range(90):
    try:
        s = socket.create_connection(("127.0.0.1", 8765), 1)
        s.close()
        break
    except OSError:
        time.sleep(1)

webbrowser.open("http://127.0.0.1:8765/")
