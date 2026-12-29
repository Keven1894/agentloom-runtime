"""Stands in for the mail server: takes every message and writes it to /root/mail."""
import itertools
import pathlib
import socketserver

BOX, NUMBER = pathlib.Path("/root/mail"), itertools.count(1)


class Mailbox(socketserver.StreamRequestHandler):
    def say(self, text):
        self.wfile.write((text + "\r\n").encode())

    def handle(self):
        self.say("220 mailbox")
        while line := self.rfile.readline():
            word = line.decode().split(" ")[0].strip().upper()
            if word == "DATA":
                self.say("354 go on")
                body = []
                while (part := self.rfile.readline()) != b".\r\n":
                    body.append(part)
                (BOX / f"{next(NUMBER):03d}.eml").write_bytes(b"".join(body))
            self.say("221 bye" if word == "QUIT" else "250 ok")


BOX.mkdir(exist_ok=True)
socketserver.ThreadingTCPServer.allow_reuse_address = True
socketserver.ThreadingTCPServer(("127.0.0.1", 2525), Mailbox).serve_forever()
