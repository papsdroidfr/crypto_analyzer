import time
from luma.core.interface.serial import i2c
from luma.core.render import canvas
from luma.oled.device import ssd1309


serial = i2c(port=1, address=0x3C)
device = ssd1309(serial, width=128, height=64, rotate=0)

print("Test SSD1309 128x64 en cours... Ctrl+C pour quitter.")

try:
    while True:
        with canvas(device) as draw:
            draw.rectangle(device.bounding_box, outline="white", fill="black")
            draw.text((18, 12), "SSD1309", fill="white")
            draw.text((10, 30), "Ecran 128 x 64", fill="white")
            draw.line((0, 52, 127, 52), fill="white")
            draw.text((26, 54), "Affichage OK", fill="white")

        time.sleep(1)
except KeyboardInterrupt:
    print("Test arrêté.")
