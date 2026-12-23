import random
import time, datetime
import struct
import base64

class Client_UUID(object): #Huge thanks to github user fweak for helping me figure out the mystery of the client_uuid. made some discord "science" notes here: https://docs.google.com/document/d/1b5aDx7S1iLHoeb6B56izZakbXItA84gUjFzK-0OBwy0
    __slots__ = ['userID', 'randomPrefix', 'creationTime', 'eventNum', 'UUID']
    def __init__(self, userID, creationTime="now", eventNum=0):
        self.userID = int(userID)
        num = int(4294967296 * random.random())
        self.randomPrefix = num if num<=2147483647 else num-4294967296
        self.creationTime = int(time.mktime(datetime.datetime.now().timetuple()) * 1000) if creationTime == "now" else creationTime
        self.eventNum = eventNum
        self.UUID = ""

    @staticmethod
    def _to_i32(val):
        """Wrap any int into the signed 32-bit range (two's complement, modulo 2**32)."""
        u32 = val & 0xFFFFFFFF
        return u32 if u32 <= 0x7FFFFFFF else u32 - 0x100000000

    def calculate(self, eventNum, userID, increment):
        if eventNum == "default":
            eventNum = self.eventNum
        if userID == "default":
            userID = self.userID
        else:
            userID = int(userID)

        buf = bytearray(struct.pack('24x'))
        buf[0:4] = struct.pack("<i", self._to_i32(userID))
        buf[4:8] = struct.pack("<i", self._to_i32(userID >> 32))
        buf[8:12] = struct.pack("<i", self._to_i32(self.randomPrefix))
        buf[12:16] = struct.pack("<i", self._to_i32(self.creationTime))
        buf[16:20] = struct.pack("<i", self._to_i32(self.creationTime >> 32))
        buf[20:24] = struct.pack("<i", self._to_i32(eventNum))

        if increment:
            self.eventNum += 1
        self.UUID = base64.b64encode(buf).decode('ascii')
        return self.UUID

    def refresh(self, resetEventNum=True, creationTime="now"):
        num = int(4294967296 * random.random())
        self.randomPrefix = num if num<=2147483647 else num-4294967296
        self.creationTime = int(time.mktime(datetime.datetime.now().timetuple()) * 1000) if creationTime == "now" else creationTime
        if resetEventNum:
            self.eventNum = 0
        return self.calculate(eventNum="default", userID="default", increment=True)

    @staticmethod
    def parse(client_uuid):
        decoded_client_uuid = base64.b64decode(client_uuid)
        unpacked = [struct.unpack('<I', decoded_client_uuid[4*i:4*i+4])[0] for i in range(6)]
        UUIDdata = {}
        userIDguess = (unpacked[1]<<32) + unpacked[0]
        UUIDdata['userID'] = repr(userIDguess)
        UUIDdata['randomPrefix'] = struct.unpack('<i', decoded_client_uuid[8:12])[0]
        creationTimeGuess = (unpacked[4]<<32) + unpacked[3]
        UUIDdata['creationTime'] = creationTimeGuess
        UUIDdata['eventNum'] = struct.unpack('<i', decoded_client_uuid[20:24])[0]
        return UUIDdata
