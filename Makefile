APP = build/AlbumCapture.app
BIN = $(APP)/Contents/MacOS/AlbumCapture
.PHONY: build test
build: $(BIN)
$(BIN): mac/Capture.swift mac/Info.plist
	mkdir -p $(APP)/Contents/MacOS
	cp mac/Info.plist $(APP)/Contents/
	xcrun swiftc -parse-as-library -O -target $$(uname -m)-apple-macosx14.0 mac/Capture.swift -o $(BIN)
	codesign --force --sign - $(APP)
test:
	python3 -m unittest discover -s tests -v
