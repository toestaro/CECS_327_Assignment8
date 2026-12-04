import os
import socket
import zoneinfo
import collections
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv

import psycopg2
from psycopg2 import sql

load_dotenv()   # allow to use env

# match the strings to the client
Q1 = "What is the average moisture inside our kitchen fridges in the past hours, week and month?"
Q2 = "What is the average water consumption per cycle across our smart dishwashers in the past hour, week and month?"
Q3 = "Which house consumed more electricity in the past 24 hours, and by how much?"

# configurations
# label when sharing is enabled --> database will only have teammate's data after sharing
SHARING_START = None

TABLES = {}
SENSORS = []
DEVICE_UIDS = {}
LOCAL_HOUSE = os.environ.get("LOCAL_HOUSE", "A")  # my house
PEER_HOUSE = os.environ.get("PEER_HOUSE", "B")   # teammate's house

# DataNiz metadata: sensor's ID --> house, device, and type
# list keys in the JSON file that are not the sensor's ID ^
NOT_SENSOR_KEYS = ('timestamp', 'topic', 'parent_asset_uid', 'asset_uid', 'board_name')

# finds the tables by the ending --> <prefix>_virtual and <prefix>_metadata automatically
def find_database_tables(conn):
    # create cursor --> allows Python to send SQL and read results
    with conn.cursor() as cur:
        cur.execute("""
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = 'public'
        """)
        # get the items in the list of rows
        item_names = [r[0] for r in cur.fetchall()]

    # pull out the prefixes for virtual and metadata and put it in a set of collections w/ no dupes/orders
    # n[:-8] ==> everything except the last 8 characters since "_virtual" has 8 char
    virtual = {n[:-len("_virtual")] for n in item_names if n.endswith("_virtual")}
    meta = {n[:-len("_metadata")] for n in item_names if n.endswith("_metadata")}

    # prefixes that have both tables ==> prefix names cannot be mixed up
    prefixes = sorted(virtual & meta)

    # problem case
    if not prefixes:
        raise RuntimeError("No <prefix>_virtual / <prefix>_metadata table pair found.")
    if len(prefixes) > 1:
        print(f"Warning: multiple table pairs found {prefixes}, using '{prefixes[0]}'")

    # build and return table names
    p = prefixes[0]
    return f"{p}_virtual", f"{p}_metadata"

# classify the names and group it to its appropriate name --> if it has "moisture.." in the name ==> "moisture"
def classify(field):
    f = field.lower()
    if "moisture"   in f: return "moisture"
    if "thermistor" in f: return "thermistor"
    if "ammeter"    in f: return "ammeter"
    if "water"      in f: return "water"
    return None

# load the devices from the table's metadata
def load_devices_metadata(conn, meta_table, house):
    # {} empty slot that will be inserted by the Identifier meta_table (ex. assignment7_metadata)
    query = sql.SQL('SELECT "assetUid", "assetType" FROM {}').format(sql.Identifier(meta_table))

    # fetch all the information inside the metadata and connect it to the correct "device" and "house"
    with conn.cursor() as cur:
        cur.execute(query)
        rows = cur.fetchall()
    return {
        uid: {"device": str(asset_type).strip().lower(), "house": house}
        for uid, asset_type in rows
    }

# load the sensors and return a list w one entry per sensor
def load_sensors(conn, virtual_table, metadata_devices):
    query = sql.SQL("""
        SELECT DISTINCT payload->>'parent_asset_uid', payload->>'board_name', key
        FROM {}, json_each_text(payload)
        WHERE key NOT IN %s
    """).format(sql.Identifier(virtual_table))
    with conn.cursor() as cur:
        cur.execute(query, (NOT_SENSOR_KEYS,))  # NOT_SENSOR_KEYS replace %s
        rows = cur.fetchall()

    # loop thru the results and make a list
    sensors = []
    for uid, board, field in rows:
        # look for keynames
        sensor_type = classify(field)
        if sensor_type is None or uid not in metadata_devices:
            continue

        # build dictionary and add to the list
        sensors.append({
            "house": metadata_devices[uid]["house"],
            "device": metadata_devices[uid]["device"],
            "type": sensor_type,
            "board": board,
            "field": field,
        })
    return sensors

# opens its own connection, finds the tables, loads devices and sensors
def load_source(source, house):
    conn = connection(source)
    try:
        # find tables in database and separate to virtual and metadata --> load into the devices and sensors
        virtual_table, meta_table = find_database_tables(conn)
        devices = load_devices_metadata(conn, meta_table, house)
        DEVICE_UIDS[source] = set(devices)
        sensors = load_sensors(conn, virtual_table, devices)
    finally:
        conn.close()

    # put both our databases in a dictionary
    TABLES[source] = virtual_table
    return sensors

# detect when sharing starts in the database
def detect_sharing_start(local_table, peer_uids):
    # check if it exists first
    if not peer_uids:
        return None
    conn = connection("local")
    try:
        query = sql.SQL(""" 
            SELECT MIN((payload->>'timestamp')::bigint)
            FROM {}
            WHERE payload->>'parent_asset_uid' = ANY(%s)
        """).format(sql.Identifier(local_table))
        # inside the query with {} or %s --> replace w query and a list of teammate's uid in their data
        with conn.cursor() as cur:
            cur.execute(query, (list(peer_uids),))
            ts = cur.fetchone()[0]  # get the timestamp

    finally:
        conn.close()
    # if timestamp doesn't exist in your database --> None
    if ts is None:
        return None
    # else return the timestamp + 1 minute later (make sure it doesn't miss any of the teammate's data)
    return datetime.fromtimestamp(ts, tz=timezone.utc) + timedelta(minutes=1)

# Assumptions
ASSUMED_VOLTS = 120.0        # ammeter gives amps only, so we assume US household voltage
LITERS_TO_GALLONS = 0.264172
MAX_GAP_SECONDS = 300        # readings come every 1 min; a bigger gap means data was missing, so don't count it

PST = zoneinfo.ZoneInfo("America/Los_Angeles")

# using metadata to find one house's sensors of one type
def sensorFor(house, sensorType):
    return [s for s in SENSORS if s["house"] == house and s["type"] == sensorType]

def connection(source):
    # source is "local" (my database) or "peer" (teammate's database)
    url = os.environ.get("LOCAL_DB_URL" if source == "local" else "PEER_DB_URL")
    if not url:
        raise RuntimeError(f"Missing environment variable for the {source} database")
    return psycopg2.connect(url)

# reads one sensor's values between 2 times from either databases
def fetchReadings(source, sensorIds, start, end):
    # if it's read from teammate's database
    if source == "peer":
        origin = "peer-fetched"
    # my database
    elif sensorIds["house"] == LOCAL_HOUSE:
        origin = "local"
    # replicated data from mine and teammate's database
    else:
        origin = "shared-copy"

    # sql query
    query = sql.SQL("""
        SELECT (payload->>'timestamp')::bigint AS ts, (payload->>%s)::float AS val
        FROM {} 
        WHERE payload->>'board_name' = %s
          AND (payload->>'timestamp')::bigint >= %s
          AND (payload->>'timestamp')::bigint < %s
          AND payload->>%s IS NOT NULL
        ORDER BY ts
    """).format(sql.Identifier(TABLES[source]))

    # running it
    connect = connection(source)
    try:
        curr = connect.cursor()
        curr.execute(query, (sensorIds["field"], sensorIds["board"],
                             int(start.timestamp()), int(end.timestamp()), sensorIds["field"]))
        rows = curr.fetchall()
    finally:
        # close connection even if something goes wrong
        connect.close()

    # clean up
    return [(datetime.fromtimestamp(ts, tz=timezone.utc), val, sensorIds["house"], origin) for ts, val in rows]

def teammateDataWindowComplete(start):
    if SHARING_START is None:
        raise RuntimeError("SHARING_START is not set yet.")
    return start >= SHARING_START

def readingsForSensor(sensor, start, end):
    # my house: everything in my database
    if sensor["house"] == LOCAL_HOUSE:
        return fetchReadings("local", sensor, start, end)

    # sharing has not started yet: all of the teammate's data is in their database
    if SHARING_START is None:
        return fetchReadings("peer", sensor, start, end)

    # teammate's house, where window is complete after sharing: our copy is complete
    if teammateDataWindowComplete(start):
        return fetchReadings("local", sensor, start, end)

    # window starts before sharing: old part from the teammate's database
    # newer part from our copy --> make sure to not overlap and sort separately
    oldPart = fetchReadings("peer", sensor, start, min(end, SHARING_START))
    newPart = []
    if end > SHARING_START:
        newPart = fetchReadings("local", sensor, SHARING_START, end)
    return oldPart + newPart

def getHouseReadings(house, sensorType, start, end):
    readings = []
    for sensor in sensorFor(house, sensorType):
        readings += readingsForSensor(sensor, start, end)
    readings.sort(key=lambda r: r[0])
    return readings

# helpers
def toPST(utcTime):
    return utcTime.astimezone(PST).strftime("%Y-%m-%d %I:%M %p %Z")

def originSummary(readings):
    # e.g. "120 local, 50 peer-fetched" - shows where the data came from
    counts = collections.Counter(r[3] for r in readings)
    return ", ".join(f"{n} {name}" for name, n in counts.items()) or "no data"


def average(readings, unit, factor=1.0):
    if not readings:
        return "no data"
    avg = sum(r[1] for r in readings) / len(readings) * factor
    return f"{avg:.2f} {unit} ({originSummary(readings)})"


def energyKwh(readings):
    # readings = time-sorted (timestamp, amps, ...) from ONE sensor.
    # energy = volts x amps x hours / 1000, between each pair of consecutive readings
    total = 0.0
    for i in range(1, len(readings)):
        seconds = (readings[i][0] - readings[i - 1][0]).total_seconds()
        if seconds > MAX_GAP_SECONDS:
            continue  # data was missing here, don't guess
        avgAmps = (readings[i][1] + readings[i - 1][1]) / 2
        total += ASSUMED_VOLTS * avgAmps * (seconds / 3600) / 1000
    return total


def houseEnergy(house, start, end):
    # energy is computed per ammeter (each is its own time series), then added up per house
    perDevice = {}
    origins = []
    for sensor in sensorFor(house, "ammeter"):
        readings = readingsForSensor(sensor, start, end)
        perDevice[sensor["device"]] = perDevice.get(sensor["device"], 0) + energyKwh(readings)  # prevents override so device can have more than 1 entry
        origins += readings
    return sum(perDevice.values()), perDevice, origins

# query answers
# WINDOWS: label and length of time (1 hour, 7 days, 30 days)
WINDOWS = [
    ("past hour", timedelta(hours=1)),
    ("past week", timedelta(days=7)),
    ("past month", timedelta(days=30))
]

# each window, each house, gets readings and averages them
def averageByWindow(title, sensorType, unit, factor=1.0):
    now = datetime.now(timezone.utc)
    lines = [f"{title}, as of {toPST(now)}:"]
    # show when sharing starts in the query answers
    if SHARING_START is not None:
        lines.append(f"(teammate data copied locally since {toPST(SHARING_START)}.")
    for label, length in WINDOWS:
        parts = []
        for house in (LOCAL_HOUSE, PEER_HOUSE):
            readings = getHouseReadings(house, sensorType, now-length, now)
            parts.append(f"House {house}: {average(readings, unit, factor)}")
        lines.append(f"{label}: " + " | ".join(parts))
    return "\n".join(lines)

def handleFridgeMoisture():
    return averageByWindow("Average fridge moisture", "moisture", "V")

def handleDishwasherWater():
    return averageByWindow("Average dishwasher water consumption", "water", "gal", LITERS_TO_GALLONS)

def handleElectricityComparison():
    now = datetime.now(timezone.utc)
    start = now - timedelta(hours=24)
    results = {house: houseEnergy(house, start, now) for house in (LOCAL_HOUSE, PEER_HOUSE)}

    lines = [f"Electricity use, past 24 hours (as of {toPST(now)}), assuming {ASSUMED_VOLTS:.0f} V:"]
    for house, (total, perDevice, readings) in results.items():
        devices = ", ".join(f"{d} {kwh:.3f}" for d, kwh in perDevice.items()) or "no sensors configured"
        lines.append(f"  House {house}: {total:.3f} kWh ({devices}) [{originSummary(readings)}]")

    totalA, totalB = results[LOCAL_HOUSE][0], results[PEER_HOUSE][0]
    if totalA == totalB:
        lines.append("Both houses used the same amount.")
    else:
        higher = LOCAL_HOUSE if totalA > totalB else PEER_HOUSE
        lines.append(f"House {higher} used more, by {abs(totalA - totalB):.3f} kWh.")

    # if there's no data in the readings for the houses
    if any(not readings for _, _, readings in results.values()):
        lines.append("  Note: a house has no data in this window, so the comparison is incomplete.")
    return "\n".join(lines)

QUERY_HANDLERS = {
    Q1: handleFridgeMoisture,
    Q2: handleDishwasherWater,
    Q3: handleElectricityComparison
}

def processQuery(query):
    handler = QUERY_HANDLERS.get(query)
    # check if user uses the correct query questions
    if handler is None:
        return "Sorry, this query cannot be processed. Please try one of the supported queries."
    return handler()


def main():
    global SENSORS, SHARING_START

    # local database will load --> if peer is not available it will run local
    SENSORS = load_source("local", LOCAL_HOUSE)
    try:
        SENSORS += load_source("peer", PEER_HOUSE)
    except Exception as e:
        print(f"Peer database is not loaded: {e}")

    print(TABLES, len(SENSORS))
    print(set((s["house"], s['device']) for s in SENSORS))

    # check if SHARING_START has been enabled
    if "peer" in DEVICE_UIDS:
        SHARING_START = SHARING_START or detect_sharing_start(TABLES["local"], DEVICE_UIDS["peer"])
    if SHARING_START is None:
        print("Sharing has not started...")
    else:
        print(f"Sharing started at {toPST(SHARING_START)}")

    # allow user to input port number
    port = int(input("Enter port number of the server: "))
    mySocket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    mySocket.bind(("0.0.0.0", port))
    mySocket.listen(5)
    print(f"Server is listening on port {port}...")
    incomingSocket, incomingAddress = mySocket.accept()

    while True:
        # receive data from client
        data = incomingSocket.recv(1024)

        # if bytes is empty = client disconnected
        if not data:
            print(f"{incomingAddress} is disconnected...")
            break

        # turn bytes --> string --> uppercase
        query = data.decode('utf-8')
        print(f"Received: {query}")

        # process queries
        try:
            response = processQuery(query)
        except Exception as e:
            response = f"Server error while processing the query: {e}"

        # respond to client with data
        incomingSocket.send(bytearray(response, encoding='utf-8'))

    incomingSocket.close()

if __name__ == '__main__':
    main()