# Pom-Poms-Final-Project
Silly Seal Saloon: Global Warming Shop. 

1. Download main3.py, nau7802.py, and templates folder. Those are the working files. The pinout can be found in the main3.py file in the comments at the start. The following dependencies will need to be downloaded: flask, RPi.GPIO, smbus2
2. For the strain sensor, I2C needs to be activated as well as verifying that it works.
3. After downloading the files, dependencies, and activating/verifying I2C, run main3.py. In the terminal, it should give the ip address to activate go to the UI.

 Order a drink:
   - Idle (Blinking Green LED): Wave your hand within `10 cm` of the ultrasonic sensor to unlock the menu.
   - Ready (Blinking Red LED): Select a drink and sugar level (`0%`, `50%`, or `100%`) and press **Order** (locks again after `2 minutes` of inactivity).
   - Dispensing (Solid Red LED): The turntable rotates through Drink, Sugar, Boba, and Mixer stations automatically.
   - Complete (Solid Green LED): Remove your drink from the pickup station.

Gemini was used in all files. 
