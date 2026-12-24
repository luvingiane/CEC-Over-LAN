import Gio from 'gi://Gio';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const IFACE = `<node>
  <interface name="org.claude.FocusPid">
    <method name="Get">
      <arg type="i" direction="out" name="pid"/>
      <arg type="s" direction="out" name="wm_class"/>
      <arg type="s" direction="out" name="app_id"/>
      <arg type="s" direction="out" name="title"/>
    </method>
    <method name="ActivatePid">
      <arg type="i" direction="in" name="pid"/>
      <arg type="b" direction="out" name="ok"/>
    </method>
    <method name="SetPanel">
      <arg type="s" direction="in" name="app_id"/>
      <arg type="s" direction="in" name="side"/>
      <arg type="i" direction="in" name="width_px"/>
      <arg type="b" direction="out" name="ok"/>
    </method>
    <method name="HidePanel">
      <arg type="s" direction="in" name="app_id"/>
      <arg type="b" direction="out" name="ok"/>
    </method>
  </interface>
</node>`;

export default class FocusPidExtension extends Extension {
    enable() {
        this._impl = Gio.DBusExportedObject.wrapJSObject(IFACE, this);
        this._impl.export(Gio.DBus.session, '/org/claude/FocusPid');
        this._owner = Gio.bus_own_name_on_connection(
            Gio.DBus.session, 'org.claude.FocusPid',
            Gio.BusNameOwnerFlags.NONE, null, null);
    }

    disable() {
        if (this._owner) { Gio.bus_unown_name(this._owner); this._owner = 0; }
        if (this._impl) { this._impl.unexport(); this._impl = null; }
    }

    Get() {
        const w = global.display.focus_window;
        if (!w)
            return [0, '', '', ''];
        return [w.get_pid(), w.get_wm_class() || '',
                w.get_gtk_application_id() || '', w.get_title() || ''];
    }

    ActivatePid(pid) {
        for (const actor of global.get_window_actors()) {
            const w = actor.meta_window;
            if (w && w.get_pid() === pid) {
                w.activate(global.get_current_time());
                return true;
            }
        }
        return false;
    }

    _byAppId(appId) {
        for (const actor of global.get_window_actors()) {
            const w = actor.meta_window;
            if (w && w.get_gtk_application_id() === appId)
                return w;
        }
        return null;
    }

    // The app's window as a full-height panel on one side of the screen, above the others, focused.
    SetPanel(appId, side, widthPx) {
        const w = this._byAppId(appId);
        if (!w)
            return false;
        if (w.minimized)
            w.unminimize();
        const area = w.get_work_area_current_monitor();
        const width = Math.min(Math.max(widthPx, 200), area.width);
        const x = side === 'left' ? area.x : area.x + area.width - width;
        w.move_resize_frame(true, x, area.y, width, area.height);
        w.make_above();
        w.activate(global.get_current_time());
        return true;
    }

    HidePanel(appId) {
        const w = this._byAppId(appId);
        if (!w)
            return false;
        w.unmake_above();
        w.minimize();
        return true;
    }
}
