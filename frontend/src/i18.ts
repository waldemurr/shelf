import i18n from "i18next";
import { initReactI18next } from "react-i18next";

const ru = {
  search: "Поиск поставщиков",
  category: "Категория",
  region: "Регион",
  price: "Цена",
  moq: "Мин. заказ",
  why: "Почему связаться",
  save: "Сохранить",
  note: "Заметка",
  discover: "Найти новых",
  account: "Кабинет",
};

const en = {
  search: "Search suppliers",
  category: "Category",
  region: "Region",
  price: "Price",
  moq: "MOQ",
  why: "Why contact",
  save: "Save",
  note: "Note",
  discover: "Discover new",
  account: "Account",
};

i18n.use(initReactI18next).init({
  resources: { ru: { translation: ru }, en: { translation: en } },
  lng: localStorage.getItem("locale") || "ru",
  fallbackLng: "ru",
  interpolation: { escapeValue: false },
});

export default i18n;