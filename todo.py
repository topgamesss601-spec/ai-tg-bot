import json
import os
from datetime import datetime
import tkinter as tk
from tkinter import ttk, messagebox

TASKS_FILE = "tasks.json"


def load_tasks() -> list[dict]:
    if os.path.exists(TASKS_FILE):
        with open(TASKS_FILE, "r", encoding="utf-8") as f:
            raw_tasks = json.load(f)

        # Поддержка старого формата: список строк.
        if raw_tasks and isinstance(raw_tasks[0], str):
            return [{"title": task, "deadline": None} for task in raw_tasks]
        return raw_tasks
    return []


def save_tasks(tasks: list[dict]) -> None:
    with open(TASKS_FILE, "w", encoding="utf-8") as f:
        json.dump(tasks, f, ensure_ascii=False, indent=2)


def is_valid_deadline(date_str: str) -> bool:
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def get_deadline_label(deadline: str | None) -> str:
    if not deadline:
        return "без дедлайна"

    today = datetime.today().date()
    due_date = datetime.strptime(deadline, "%Y-%m-%d").date()
    if due_date < today:
        return f"{deadline} (просрочено)"
    return deadline


class TodoApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("TODO Level 2 - Tkinter")
        self.root.geometry("760x460")
        self.root.minsize(700, 420)

        self.tasks = load_tasks()

        self._build_ui()
        self.refresh_table()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _build_ui(self) -> None:
        container = ttk.Frame(self.root, padding=14)
        container.pack(fill="both", expand=True)

        header = ttk.Label(container, text="Планировщик задач", font=("Segoe UI", 16, "bold"))
        header.pack(anchor="w", pady=(0, 10))

        form = ttk.Frame(container)
        form.pack(fill="x", pady=(0, 10))

        ttk.Label(form, text="Задача:").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.task_entry = ttk.Entry(form)
        self.task_entry.grid(row=0, column=1, sticky="ew", padx=(0, 12))

        ttk.Label(form, text="Дедлайн (ГГГГ-ММ-ДД):").grid(row=0, column=2, sticky="w", padx=(0, 8))
        self.deadline_entry = ttk.Entry(form, width=18)
        self.deadline_entry.grid(row=0, column=3, sticky="w")

        form.columnconfigure(1, weight=1)

        buttons = ttk.Frame(container)
        buttons.pack(fill="x", pady=(0, 10))

        ttk.Button(buttons, text="Добавить", command=self.add_task).pack(side="left")
        ttk.Button(buttons, text="Удалить выбранную", command=self.delete_selected_task).pack(side="left", padx=8)
        ttk.Button(buttons, text="Сохранить", command=self.save_tasks_to_file).pack(side="left")

        self.tree = ttk.Treeview(container, columns=("task", "deadline"), show="headings", height=12)
        self.tree.heading("task", text="Задача")
        self.tree.heading("deadline", text="Дедлайн")
        self.tree.column("task", width=480, anchor="w")
        self.tree.column("deadline", width=200, anchor="w")
        self.tree.pack(fill="both", expand=True)

        # Теги для выделения просроченных задач.
        self.tree.tag_configure("overdue", foreground="#b00020")
        self.tree.tag_configure("normal", foreground="#1f2937")

    def refresh_table(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)

        for index, task in enumerate(self.tasks):
            deadline = get_deadline_label(task["deadline"])
            tag = "overdue" if "просрочено" in deadline else "normal"
            self.tree.insert("", "end", iid=str(index), values=(task["title"], deadline), tags=(tag,))

    def add_task(self) -> None:
        title = self.task_entry.get().strip()
        deadline = self.deadline_entry.get().strip()

        if not title:
            messagebox.showwarning("Пустая задача", "Введите текст задачи.")
            return

        if deadline and not is_valid_deadline(deadline):
            messagebox.showerror("Неверная дата", "Используйте формат ГГГГ-ММ-ДД, например: 2026-04-30")
            return

        self.tasks.append({"title": title, "deadline": deadline or None})
        self.task_entry.delete(0, tk.END)
        self.deadline_entry.delete(0, tk.END)
        self.refresh_table()
        self.save_tasks_to_file(silent=True)

    def delete_selected_task(self) -> None:
        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo("Нет выбора", "Выберите задачу для удаления.")
            return

        # Удаляем по максимальному индексу к минимальному.
        for item_id in sorted((int(item) for item in selected), reverse=True):
            del self.tasks[item_id]
        self.refresh_table()
        self.save_tasks_to_file(silent=True)

    def save_tasks_to_file(self, silent: bool = False) -> None:
        save_tasks(self.tasks)
        if not silent:
            messagebox.showinfo("Сохранено", "Задачи сохранены в tasks.json")

    def on_close(self) -> None:
        self.save_tasks_to_file(silent=True)
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    TodoApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()