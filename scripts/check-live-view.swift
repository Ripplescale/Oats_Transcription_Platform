// Exercise offline HTML from the isolated CI workspace. This never opens an app profile.
import AppKit
import WebKit

final class ResultReader: NSObject, WKScriptMessageHandler {
    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "result", let text = message.body as? String else { exit(2) }
        print(text)
        exit(0)
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let reader = ResultReader()
let config = WKWebViewConfiguration()
config.websiteDataStore = .nonPersistent()
config.userContentController.add(reader, name: "result")
// The setup check uses a top-level web view at the app's actual sizes.
let size: NSSize
switch CommandLine.arguments.dropFirst(2).first {
case "minimum": size = NSSize(width: 600, height: 560)
case "default": size = NSSize(width: 680, height: 820)
case nil: size = NSSize(width: 900, height: 760)
default: exit(4)
}
let rect = NSRect(origin: .zero, size: size)
let view = WKWebView(frame: rect, configuration: config)
let window = NSWindow(contentRect: rect, styleMask: .borderless, backing: .buffered, defer: false)
window.contentView = view
window.orderFrontRegardless()
let html = try String(contentsOfFile: CommandLine.arguments[1], encoding: .utf8)
view.loadHTMLString(html, baseURL: nil)
DispatchQueue.main.asyncAfter(deadline: .now() + .seconds(60)) { exit(3) }
app.run()
